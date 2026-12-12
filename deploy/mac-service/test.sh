#!/bin/sh
# macOS-only checks for the service helper. Needs plutil; runs without root.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
H="$HERE/home-lab-service"
SOURCE_SHA=1a7c682246679f39f644f8674e8984d4b95f8799a1312ea7c7696cf7bad64f6c
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
fail=0
is() { [ "$1" = "$2" ] && echo 0 || echo 1; }
check() { # name expected(ok|reject) actual-status
  if { [ "$2" = ok ] && [ "$3" = 0 ]; } || { [ "$2" = reject ] && [ "$3" != 0 ]; }; then
    echo "pass: $1"
  else
    echo "FAIL: $1 (expected $2, status $3)"; fail=1
  fi
}

# The tracked helper is the recovered deployed source.
check "helper matches deployed source" ok "$(is "$(shasum -a 256 "$H" | cut -d' ' -f1)" "$SOURCE_SHA")"

# Rendering with the source's owner and prefix reproduces it byte for byte,
# and another owner changes only the OWNER line.
got=$(sh "$HERE/install.sh" --owner csells --prefix /opt/home-lab/ --dry-run | head -1 | cut -d' ' -f1)
check "default render reproduces source" ok "$(is "$got" "$SOURCE_SHA")"
sed -e 's|^OWNER=.*|OWNER=builder|' "$H" > "$T/rendered"
check "owner render changes one line" ok "$(is "$(diff "$H" "$T/rendered" | grep -c '^[<>]')" 2)"
sh "$HERE/install.sh" --owner 'x;rm' --dry-run >/dev/null 2>&1 && s=0 || s=$?; check "installer rejects unsafe owner" reject $s
sh "$HERE/install.sh" --prefix /opt/../etc/ --dry-run >/dev/null 2>&1 && s=0 || s=$?; check "installer rejects .. prefix" reject $s

plist() { # file label user program [extra xml]
  cat > "$1" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
 <key>Label</key><string>$2</string>
 <key>UserName</key><string>$3</string>
 <key>ProgramArguments</key><array><string>$4</string></array>
 <key>KeepAlive</key><true/>
 ${5:-}
</dict></plist>
P
}
v() { sh "$H" validate "$1" "$2" >/dev/null 2>&1 && echo 0 || echo 1; }

plist "$T/good.plist" com.home-lab.demo csells /opt/home-lab/demo/run '<key>StandardErrorPath</key><string>/opt/home-lab/demo/log</string>'
check "valid service" ok "$(v com.home-lab.demo "$T/good.plist")"
check "label outside com.home-lab" reject "$(v com.example.demo "$T/good.plist")"
check "label differs from plist" reject "$(v com.home-lab.other "$T/good.plist")"
plist "$T/user.plist" com.home-lab.demo root /opt/home-lab/demo/run
check "runs as another user" reject "$(v com.home-lab.demo "$T/user.plist")"
plist "$T/prog.plist" com.home-lab.demo csells /usr/bin/true
check "program outside prefix" reject "$(v com.home-lab.demo "$T/prog.plist")"
plist "$T/dots.plist" com.home-lab.demo csells /opt/home-lab/../../usr/bin/true
check "program path with .." reject "$(v com.home-lab.demo "$T/dots.plist")"
plist "$T/group.plist" com.home-lab.demo csells /opt/home-lab/demo/run '<key>GroupName</key><string>wheel</string>'
check "GroupName" reject "$(v com.home-lab.demo "$T/group.plist")"
plist "$T/sock.plist" com.home-lab.demo csells /opt/home-lab/demo/run '<key>Sockets</key><dict/>'
check "launchd key applied as root" reject "$(v com.home-lab.demo "$T/sock.plist")"
plist "$T/log.plist" com.home-lab.demo csells /opt/home-lab/demo/run '<key>StandardOutPath</key><string>/etc/demo.log</string>'
check "log path outside prefix" reject "$(v com.home-lab.demo "$T/log.plist")"
printf 'not a plist' > "$T/bad.plist"
check "invalid plist" reject "$(v com.home-lab.demo "$T/bad.plist")"
sh "$H" status com.home-lab.demo >/dev/null 2>&1 && s=0 || s=$?; check "mutating actions require root" reject $s

exit $fail
