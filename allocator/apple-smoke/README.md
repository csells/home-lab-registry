# Apple test workloads

Use these small fixtures to qualify the toolchain, simulator input and Metal
compute on an approved Apple environment. The fixtures were developed for the
home lab's registered Tart recipe. The same simulator project can run directly
on a Mac with Xcode. The fixtures contain no worker or signing configuration.

Run the UI test on a task-owned simulator by supplying its UDID and a private
output directory. Shut down that simulator after the check.

```sh
xcodebuild -project simulator-smoke/Smoke.xcodeproj -scheme Smoke \
  -destination "platform=iOS Simulator,id=$SIMULATOR_UDID" \
  -parallel-testing-enabled NO -resultBundlePath "$EVIDENCE/Smoke.xcresult" test
```

Verify that XCTest tapped the app's button and checked the changed label. Save
the result bundle before releasing an environment.

For a lease that requires Metal, compile and run the separate compute workload.

```sh
xcrun swiftc MetalSmoke.swift -o "$EVIDENCE/metal-smoke"
"$EVIDENCE/metal-smoke"
```

Require the expected compute result on the actual target. A simulator test does
not establish physical-device, audio, or camera availability.

## Qualify a Tart Xcode recipe

[`qualify-tart-recipe.py`](qualify-tart-recipe.py) qualifies the registered
Xcode template on a Tart host in a disposable clone, using the fixtures above.
It runs on that host as the Tart account and reads the template from the host's
registry record (`resources.templates`, the entry with `xcode`).

```sh
python3 qualify-tart-recipe.py --registry-client PATH/TO/registry.py \
  --machine MACHINE_ID --evidence "$EVIDENCE" --metal
```

It refuses to start unless exactly one stopped template exists, measured free
memory covers the template plus 4 GiB, and the data volume has 100 GiB free.
It clones the template without Tart's automatic pruning, registers the clone as
a two-hour disposable machine, boots it headless and checks the guest agent.
It then builds and runs native Swift, optionally the Metal compute check, boots
an iPhone simulator and runs the XCUITest. Logs go to the new evidence
directory. Whatever happens, it stops and deletes its own clone, then retires
its registry record. It never touches other guests or the template.
