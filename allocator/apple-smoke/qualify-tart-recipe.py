import argparse
import base64
import io
import tarfile
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

parser = argparse.ArgumentParser(description="Qualify an existing registered Tart Xcode template in a disposable clone.")
parser.add_argument("--registry-client", required=True, type=Path)
parser.add_argument("--machine", required=True)
parser.add_argument("--evidence", required=True, type=Path)
parser.add_argument("--metal", action="store_true", help="Also qualify a native Metal compute workload.")
args = parser.parse_args()
client = args.registry_client

def record(identifier):
    return json.loads(subprocess.check_output(
        [sys.executable,str(client),"get",identifier],timeout=25))["spec"]

import time,uuid,shutil,re
from datetime import datetime, timedelta, timezone
TART=shutil.which('tart')
host=record(args.machine)
template,=[v for v in host['resources']['templates'] if v.get('xcode')]
recipe=template['name']
name='lease-apple-qualification-'+uuid.uuid4().hex[:12]
logs=args.evidence;logs.mkdir(mode=0o700,parents=True,exist_ok=False)
def call(*args, **kw):
 return subprocess.check_output([TART,*args],timeout=kw.pop('timeout',30),**kw)
def inventory():
 return json.loads(call('list','--format','json'))
def record_cmd(*args,payload=None):
 return json.loads(subprocess.check_output([sys.executable,client,*args],input=payload,timeout=30))
def execute(*args,**kw):
 return call('exec',name,*args,**kw)
def script_guest(code, timeout=120):
 return call('exec','-i',name,'/bin/bash','-se',input=code.encode(),timeout=timeout)
existing=inventory()
assert len([v for v in existing if v.get('Name')==recipe and v.get('State')=='stopped'])==1
assert not any(v.get('Name')==name for v in existing)
starting_guests={v['Name'] for v in existing if v.get('Running')}
def headroom():
    pressure=subprocess.check_output(['memory_pressure','-Q'],text=True,timeout=10)
    total=int(re.search(r'has (\d+)',pressure)[1])
    free_pct=int(re.search(r'percentage: (\d+)%',pressure)[1])
    assert total > 0 and 0 <= free_pct <= 100
    vm=subprocess.check_output(['vm_stat'],text=True,timeout=10)
    unit=int(re.search(r'page size of ([0-9]+) bytes',vm)[1])
    def pages(key):
        matches=re.findall(r'^'+re.escape(key)+r': +([0-9]+)\.$',vm,re.M)
        assert len(matches)==1
        return int(matches[0])
    backed=(pages('Pages free')+pages('File-backed pages'))*unit
    assert unit>0 and 0<=backed<=total
    available=min(total*free_pct//100,backed)
    request=template['memory_mib']*1024**2
    assert available >= request, f'Available {available} bytes, need {request} bytes'
    return {'bytes':total,'available_bytes':available,'requested_bytes':request}
metrics=headroom()
print(f"Measured {metrics['available_bytes']//1024**3} GiB available for the {template['memory_mib']//1024} GiB clone; {len(starting_guests)} existing running guests.",flush=True)
store=Path(os.environ.get('TART_HOME', Path.home()/'.tart'))
assert shutil.disk_usage(store).free > 0, 'No free space on Tart storage'
tag=logs/'vm'
tag.write_text(name+'\n')
owned=False
registered=False
boot=None
try:
 print('[1/5] Cloning the registered Xcode recipe; no automatic pruning.',flush=True)
 call('clone',recipe,name,timeout=100,env={**os.environ,'TART_NO_AUTO_PRUNE':'1'})
 owned=True
 assert {v['Name'] for v in inventory() if v.get('Running')}<=starting_guests
 headroom()
 expiry=(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat()
 rid='machine-'+name
 spec={'name':'Apple build recipe qualification','capabilities':['machine','disposable-staging','macos','xcode'],
       'host':host['host'],'owner':'Home lab allocator qualification','endpoints':{},'lifecycle':'active','runbook':'Task-owned worker qualification. Use the registered parent and exact hypervisor guest identity for recovery and teardown.',
       'dependencies':[args.machine],'resources':{'kind':'machine','expires_at':expiry,'parent_machine':args.machine,
       'runtime_binding':{'kind':'guest','machine_id':args.machine,'guest_id':name},'memory_mib':template['memory_mib'],
       'vcpus':template['vcpus'],'recipe':recipe,'cleanup':'Task-owned clone; run harness releases it after evidence.'}}
 record_cmd('put',rid,'-','--revision','0',payload=json.dumps(spec).encode());registered=True
 assert record(rid)['resources']['runtime_binding']==spec['resources']['runtime_binding']
 with (logs/'tart-run.log').open('wb') as transcript:
  boot=subprocess.Popen([TART,'run','--no-graphics','--no-audio','--no-usb-accessories','--no-clipboard',name],stdout=transcript,stderr=transcript)
 for _ in range(39):
  assert boot.poll() is None,'Tart stopped before guest-agent readiness'
  try:
   if execute('/usr/bin/true',timeout=5)==b'':break
  except (subprocess.CalledProcessError,subprocess.TimeoutExpired):
   pass
  time.sleep(2)
 else:raise RuntimeError('Existing template did not expose a working Tart Guest Agent')
 print('[2/5] Fresh clone booted and accepted guest-agent commands.',flush=True)
 native=script_guest("""/usr/bin/xcodebuild -version
d=$(mktemp -d /tmp/lease-apple.XXXXXX)
printf 'print("apple-recipe-native-ok")\\n' > "$d/main.swift"
/usr/bin/xcrun swiftc "$d/main.swift" -o "$d/native"
"$d/native"
printf 'WORKDIR=%s\\n' "$d"
""",timeout=155)
 (logs/'native.log').write_bytes(native)
 assert b'apple-recipe-native-ok' in native
 work=re.search(rb'WORKDIR=(/tmp/lease-apple\.[a-zA-Z0-9]+)',native)[1].decode()
 print('[3/5] Native Swift build and executable passed in the fresh clone.',flush=True)
 if args.metal:
  source = Path(__file__).with_name('MetalSmoke.swift').read_bytes()
  binary = shlex.quote(work+'/metal-smoke')
  swift = shlex.quote(work+'/MetalSmoke.swift')
  command = f"/bin/cat > {swift}; /usr/bin/xcrun swiftc {swift} -o {binary} && {binary}"
  output = call('exec','-i',name,'/bin/bash','-se','-c',command,input=source,timeout=120)
  (logs/'metal.log').write_bytes(output)
  if b'metal-compute-verified' not in output:
   raise RuntimeError('The system Metal device failed the native compute check.')
  print('Metal compute returned the expected output.',flush=True)
 sims=json.loads(execute('/usr/bin/xcrun','simctl','list','devices','available','--json',timeout=30))['devices']
 ios=[d for runtime,devices in sims.items() if '.iOS-' in runtime for d in devices if d.get('isAvailable') and d['name'].startswith('iPhone')]
 if not ios:raise RuntimeError('The build recipe has no available iPhone simulator')
 device=ios[0]
 assert re.fullmatch(r'[a-fA-F0-9-]{36}',device['udid'])
 sim=device['udid']
 if device['state']!='Booted':execute('/usr/bin/xcrun','simctl','boot',sim,timeout=70)
 boot_result=execute('/usr/bin/xcrun','simctl','bootstatus',sim,'-b',timeout=190)
 (logs/'simulator-boot.log').write_bytes(boot_result)
 print('[4/5] The installed iPhone simulator booted in the guest.',flush=True)
 fixture = Path(__file__).with_name('simulator-smoke')
 files = sorted(path for path in fixture.rglob('*') if path.is_file())
 if not files:
  raise FileNotFoundError(f'Missing simulator test fixture directory {fixture}')
 archive = io.BytesIO()
 with tarfile.open(fileobj=archive, mode='w:gz') as pack:
  for file in files:
   pack.add(file, arcname=str(file.relative_to(fixture)))
 encoded = base64.b64encode(archive.getvalue()).decode('ascii')
 code=f'''cd "$1"
printf '%s' '{encoded}' | /usr/bin/base64 -D | /usr/bin/tar xzf -
/usr/bin/xcodebuild -project Smoke.xcodeproj -scheme Smoke -destination "platform=iOS Simulator,id=$2" -parallel-testing-enabled NO -resultBundlePath "$1/Result.xcresult" test
'''
 guest_args=[TART,'exec','-i',name,'/bin/bash','-se','--',work,sim]
 result=subprocess.run(guest_args,input=code.encode(),timeout=420,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
 (logs/'simulator-app-stderr.log').write_bytes(result.stderr)
 (logs/'simulator-app.log').write_bytes(result.stdout)
 result.check_returncode()
 output=result.stdout
 (logs/'simulator-app.log').write_bytes(output)
 assert b'TEST SUCCEEDED' in output and b'testTapUpdatesRenderedState' in output
 simultaneous={item['Name'] for item in inventory() if item.get('Running')}
 assert name in simultaneous
 (logs/'simultaneous.json').write_text(json.dumps({'other_guests_running':len(simultaneous-{name}),'original_guests_still_running':starting_guests<=simultaneous,'own_guest_running':True}))
 print('[5/5] XCUITest tapped the button and checked the updated label.',flush=True)
finally:
 if owned:
  if any(v['Name']==name and v.get('Running') for v in inventory()):
   call('stop',name,timeout=75)
  assert not any(v['Name']==name and v.get('Running') for v in inventory())
  call('delete',name)
  assert not any(v['Name']==name for v in inventory())
  print('Verified removal of the owned clone.',flush=True)
 if registered:
  row=record_cmd('get',rid)
  assert row['spec']['resources']['runtime_binding']['guest_id']==name
  record_cmd('retire',rid,'--revision',str(row['revision']))
  assert record(rid)['lifecycle']=='retired'
