# Mac service management

These scripts let agents install, restart and stop launchd services on a home-lab
Mac without the administrator password, and sign the macOS binaries they build.

- [`home-lab-service`](home-lab-service) is a narrow root helper. It manages only
  `com.home-lab.*` daemons that run as the owning account from a fixed prefix
  (`/opt/home-lab/`). It rejects other users, `GroupName`, `..` in paths, log or
  working paths outside the prefix, and every launchd key outside its allow-list,
  so a service definition cannot be used to gain root. `validate` needs no root;
  `install`, `status`, `kickstart` and `stop` run through sudo.
- [`install.sh`](install.sh) installs the helper at `/usr/local/sbin` with a
  sudoers rule that lets only the owning account run it without a password. It
  creates the prefix owned by that account and checks the rule with `visudo`.
  `--owner` and `--prefix` change only the helper's two configuration lines;
  `--dry-run` prints the rendered helper's SHA-256 and the sudoers rule.
- [`create-signing-identity.sh`](create-signing-identity.sh) creates a
  self-signed code-signing identity in the login keychain. Sign each agent-built
  binary with it and a `com.home-lab.<name>` identifier so macOS privacy grants
  survive rebuilds.

```sh
sh install.sh                   # once, as the owning account; asks for the password
sh create-signing-identity.sh   # once; approve the keychain prompts
sudo -n /usr/local/sbin/home-lab-service install com.home-lab.NAME /opt/home-lab/NAME/com.home-lab.NAME.plist
sudo -n /usr/local/sbin/home-lab-service status com.home-lab.NAME
```

## Provenance

`home-lab-service` is the source recovered from the original owner-authorized
Mac setup, unchanged. Its SHA-256 is
`1a7c682246679f39f644f8674e8984d4b95f8799a1312ea7c7696cf7bad64f6c`, which
matched the installed root-owned helper on 2026-12-11. The installer and
signing script are the reusable steps of that setup; its service-specific
migration steps, account bindings and real service definitions stay in private
deployment records.

## Tests

`sh test.sh` runs on macOS without root. It checks the helper against the
recorded source hash, the installer's rendering and input checks, and each
`validate` rule against real property lists. CI runs it on a macOS runner.
Test changes to an installed helper on a disposable Mac before replacing it.
