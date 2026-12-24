# runnerd

Ephemeral GitHub Actions runners for a GitHub organization, in Ubuntu 24.04 VMs on a workstation or a Linux host.

Each slot is a [Multipass](https://canonical.com/multipass) VM built once from `base.yaml` (Docker CE and the pinned
runner) and what the host's config adds to it (packages, apt repositories, pre-pulled images), and snapshotted,
stopped, as `clean`. For every job runnerd restores the slot to that snapshot, boots it, registers a one-job runner
with GitHub's just-in-time (JIT) API, and starts the runner in the slot. The runner takes one job and exits, and the
slot is restored again. Nothing a job leaves behind reaches the next job, and the GitHub token that registers runners
stays on the host: a slot only ever sees its own one-job registration.

runnerd runs on macOS (Multipass on QEMU), on Windows 11 Pro (Multipass on Hyper-V) and on Ubuntu 24.04 (Multipass on
QEMU with KVM: an EC2 instance with nested virtualization, say). It is one Python file with no dependencies outside
the standard library.

A pool of Linux hosts needn't build every slot from `base.yaml`: one host makes an image of a built slot, and the
others make their slots from that file (see The slot image).

## Security

runnerd registers its runners for the whole organization, in the runner group `runner_group_id` names (1, the
**Default** group, if left out). Any repository the group serves can send jobs to the host.

### A workstation: keep these runners away from public repositories

GitHub doesn't let a runner group serve public repositories unless you turn on **Allow public repositories** for it:
leave that off. A pull request from a fork of a public repository would otherwise run its code on your machine. On a
Mac and on Windows runnerd has no firewall rules for the slots: a job there reaches whatever the workstation's network
lets a VM reach.

### A Linux host that serves public repositories

A Linux host set up as in Setup: Linux may serve a runner group that allows public repositories. Three things keep a
job in its slot:

- **The VM is restored after every job.** A job is root in its own VM only, and the next job boots the clean
  snapshot: nothing a job leaves behind, a root-owned file or a systemd unit included, reaches another job.
- **The host's firewall rules for the slots** (`linux/slots.nft`, and the rule between slots). They drop what a slot
  sends through the host to a private IPv4 address (10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12 and
  192.168.0.0/16) or over IPv6, what it sends to the host itself, DNS and DHCP apart, and what it sends to another
  slot. So a job can't reach the host's SSH port, the host's network (on EC2, the VPC and its resolver) or another
  job's VM. It reaches DNS, which the host answers, and the internet. A unit loads the rules at boot, before
  Multipass starts. Multipass doesn't start if they don't load, and `run` starts no slot unless they are loaded as
  they ship (see What runnerd does on its own).
- **A slot can't reach the host's role.** The instance metadata service's address (169.254.169.254) is one of the
  private addresses the rules drop, so a job can't ask for the credentials of the instance's role. The GitHub token
  that registers runners stays on the host too: a slot only ever sees its own one-job registration.

What doesn't change:

- **A job keeps what its own workflow gives it:** its secrets, and the roles its repository may assume. Nothing here
  keeps a job from sending them anywhere on the internet.
- **The boundary between a job and the host is KVM.** A job that breaks out of its VM is on the host.
- **Pull requests from forks need approval** before their workflows run: keep that setting (the organization's
  Actions settings, under fork pull request workflows). Once approved, a fork's job is a job like any other.

Two things the rules rest on:

- They name Multipass's bridges and the slots' ports by pattern (`mpqemubr*` and `tap-*`), as Multipass 1.17.2 names
  them: `mpqemubrzone1` and `tap-<11 hex digits>`. A Multipass that named them otherwise would leave the slots
  unfiltered. So the setup checks the names with a VM of your own before the service ever starts, and holds the
  snap's refreshes: before runnerd runs on another Multipass, check them again (see Operating).
- `run` checks the rules when it starts, not while it serves. Don't flush the ruleset under it: `nft flush ruleset`,
  and a firewall tool that does the same, removes these tables with the rest. `/usr/local/sbin/runnerd-slot-rules`
  puts them back.

The workstation advice above stands for workstations.

## Labels: who gets these runners

The slots carry the labels in the config's `labels`. The workstation examples (`mac.json` and `windows.json`) give
them `ci`, `ephemeral`, their architecture (`X64` or `ARM64`), and `location:` / `host:` labels, and leave out
`self-hosted`, `Linux` and any OS release label. A job lands on these slots only when every label in its `runs-on` is
among them, so existing workflows that ask for `self-hosted` keep their runners.

`ec2.json` is the other case: the example of a pool that takes over the jobs of runners registered the usual way.
Those runners carry `self-hosted`, `Linux` and `X64`, and workflows ask for them in `runs-on`. A just-in-time runner
carries only the labels runnerd gives it, so the example names `self-hosted`, `Linux` and `X64` itself, with `noble`
and `ci`: the pool takes those workflows' jobs, and none of them has to change. That is also why the workstation
examples leave these labels out: a workstation shouldn't take every job that asks for `self-hosted`.

To share jobs between these slots and runners elsewhere (in the cloud, say), give both a common label (`ci` in the
examples) and have the jobs that may run anywhere ask for just that one. A job that needs a particular architecture
adds `X64` or `ARM64`.

A laptop pool sleeps and travels with the laptop, so a job there can die midway. Send it only jobs that are safe to
rerun and that don't create cloud resources.

## Hosts

The example configs, for a Mac and a Windows desktop with 128 GB each, and for an EC2 instance with 4 vCPUs and 16 GB
(m7i-flex.xlarge):

| | `mac.json` | `windows.json` | `ec2.json` |
| --- | --- | --- | --- |
| Slots | 3 × 4 vCPU, 16 GB | 5 × 8 vCPU, 2–16 GB (Dynamic Memory) | 3 × 2 vCPU, 4 GB |
| A slot's disk | 60 GB | 60 GB | 30 GB |
| Arch label | `ARM64` | `X64` | `X64` |
| Multipass driver | `qemu` | `hyperv` (see Setup: Windows) | `qemu`, on KVM (see Setup: Linux) |
| Power | runs only on AC power; idle runners are released on battery | always on | always on |
| Runs as | a LaunchAgent, as you | a scheduled task, as you | a systemd service, as root |
| Firewall rules for the slots | none | none | nftables (see Security) |

### Dynamic Memory (Windows)

By default a Hyper-V VM holds all of its `memory` for as long as it runs, used or not: five idle 16 GB slots hold
80 GB. `dynamic_memory` in `windows.json` hands the slots Hyper-V Dynamic Memory instead:

```json
"dynamic_memory": {"minimum": "2G", "startup": "4G", "maximum": "16G", "buffer": 20}
```

A slot boots with `startup`. Hyper-V adds memory as the job needs it, up to `maximum`, and takes back what it stops
using, down to `minimum`. `buffer` is the percentage it keeps spare on top of what the slot uses (5 to 2000; 20 if
left out). Sizes take `M` or `G`. runnerd sets this on every slot after every restore, while the slot is off, because
restoring a snapshot can bring back the memory settings the snapshot was taken with.

So `dynamic_memory` works with `reset: "snapshot"` (the default) only. There, `memory` sizes the slot at `build` and
has no effect after that. With `reset: "relaunch"`, every launch gives the slot its fixed `memory`, and runnerd
doesn't set Dynamic Memory.

Leave `dynamic_memory` out to give every slot its fixed `memory`. Multipass on the Mac has nothing like it.

## Configuration

`org`, `host`, `multipass`, `slots`, `labels` and exactly one of `token_file` and `token_command` are required; the
other keys have defaults.

| Key | Meaning |
| --- | --- |
| `org` | The GitHub organization the runners register with. |
| `host` | Names the slots: `<host>-1`, `<host>-2`, ... Names their runners too, unless `runner_prefix` does. |
| `runner_prefix` | Names the runners: `<runner_prefix>-<n>-<8 hex>`, `<n>` the slot's number; `host` if left out. |
| `multipass` | Full path of the `multipass` CLI. |
| `slots`, `cpus`, `memory`, `disk` | How many slots, and each one's size: 4 CPUs, `16G` and `60G` if left out. |
| `image` | The Multipass image; `noble` if left out. A slot image's file, as a `file://` URL (see The slot image). |
| `cloud_init` | The slots' cloud-init file, relative to the config file, or a full path; `base.yaml` if left out. |
| `labels` | The runners' labels. |
| `runner_group_id` | The runner group; 1 (Default) if left out. |
| `token_file` or `token_command` | Exactly one: the token's file, or a command that prints it (see GitHub token). |
| `require_ac_power` | macOS: serve jobs only on AC power; `false` if left out. |
| `reset` | `snapshot` (default) or `relaunch` (see Operating). |
| `dynamic_memory` | Windows, with `reset: "snapshot"`: see above. Left out, every slot has its fixed `memory`. |
| `apt_repositories` | apt repositories to add to the slots, each with its key's fingerprint (see Slot contents). |
| `packages` | Debian packages to install in the slots, from Ubuntu's archive and `apt_repositories`. |
| `prepull_images` | Images to pull into the slots, so that a job doesn't. |

`runner_prefix`, or `host` without it, must be unique per host in the organization: at start, runnerd removes the
runners under that name that it didn't register (see Operating). A host needs `runner_prefix` when its slots come from
an image that other hosts boot too (see What goes where on a Linux host).

The config doesn't load unless both keys are letters, digits, `.`, `_` and `-`, with a letter or a digit first, and
short enough for a runner's name to have 64 characters at most: 53 with up to 9 slots, 52 with 10 to 99. GitHub
documents no rule for a self-hosted runner's name. For the [runners it hosts][runner-name] it documents these
characters, and 1 to 64 of them (read 2026-12-21). Multipass takes less in a slot's name: letters, digits and `-`, a
letter first.

[runner-name]: https://docs.github.com/en/rest/actions/hosted-runners#create-a-github-hosted-runner-for-an-organization

`token_command` is a list of strings: the program, by its full path, then its arguments. It gets 60 s each time.

`base.yaml` sets the AWS SDKs' default region to `us-west-1`: change its `region` line to suit your jobs, then
rebuild. It pre-pulls no image: `prepull_images` does. `mac.json` and `windows.json` name `postgres:18`, which
`base.yaml` pulled before.

### Slot contents

A pool adds to `base.yaml`'s slot in its config, without a fork of `base.yaml`: apt repositories, packages, and images
to pre-pull. Each key may be left out; without them, a slot is `base.yaml`'s. The three, as in `ec2.json`, with fewer
packages:

```json
"apt_repositories": [
  {
    "name": "infrahouse-release",
    "url": "https://release-noble.infrahouse.com/",
    "suite": "noble",
    "components": ["main"],
    "key_url": "https://release-noble.infrahouse.com/DEB-GPG-KEY-release-noble.infrahouse.com",
    "key_fingerprint": "F251F649638B680236DCF9BB8FF1CE88CA0D5F6D"
  }
],
"packages": ["golang", "packer", "skeema"],
"prepull_images": []
```

- `packages`: Debian package names (lowercase letters, digits, `+`, `-` and `.`), from Ubuntu's archive or one of
  `apt_repositories`.
- `apt_repositories`: objects with all six keys. `name` (lowercase letters, digits and `-`) names the repository's
  keyring and source in the slot. `url` and `key_url` are `https://` URLs, without a user, a query or a fragment.
  `suite` and each of `components` are letters, digits and `._-`. `key_fingerprint` is the full fingerprint of the
  key that signs the repository: 40 hex digits (64 for the newer keys), without spaces.
- `prepull_images`: images as `docker pull` takes them: `postgres:18`, `ghcr.io/owner/tool:1.2`, or a name with
  `@sha256:` and its digest.

runnerd checks every value when it reads the config, and the config doesn't load if a value is of the wrong type, or
holds anything outside those forms: whitespace, a quote, `;`, `$`, a backtick or a parenthesis among them.

`build` installs the contents in each slot once the slot has launched and `base.yaml`'s setup has finished, before it
stops the slot and takes the clean snapshot, so a job pays nothing for them. With `reset: "relaunch"`, every launch
installs them too. runnerd sends the slot the values, as a JSON document, and the script that installs them
(`SLOT_CONTENTS_SCRIPT` in `runnerd.py`), with `multipass transfer` from standard input: no file is written on the
host. The script runs as root in the slot, checks every value again, and passes each to `curl`, `gpg`, `apt-get` or
`docker` as an argument of its own, never through a shell. In this order:

1. Each repository. Its key is downloaded from `key_url`. The file must hold one primary key, whose fingerprint is
   `key_fingerprint`; only then does that key go into the repository's own keyring,
   `/etc/apt/keyrings/runnerd-<name>.gpg`, which the repository's source,
   `/etc/apt/sources.list.d/runnerd-<name>.sources`, names in `Signed-By`. No other source trusts the key.
2. `apt-get update`, which fails if any source doesn't answer, and `apt-get install` of the packages.
3. `docker pull` of each image.

A failure fails that slot's build, and the log says what failed: a key that doesn't download, a key with another
fingerprint (the log has both, and the repository's name), a repository that doesn't answer, a package apt doesn't
know, an image that doesn't pull. It isn't a hung launch, and `build` doesn't try it again: fix the cause, then
`build --force`. The slot is left as it is, with no snapshot, to be looked into (`multipass exec <slot> -- ...`).

The contents have a time of their own, besides the launch's: on Linux, `CONTENTS_SECONDS`, 600 s, for the transfers
and the install together; on a Mac and on Windows, 30 minutes. Contents that take longer fail the slot, as above: slow
contents never pass for a hung launch. Why 600 s: apt's numbers for `ec2.json`'s packages on top of `base.yaml`'s are
313 packages, 365 MB to download and 1279 MB installed (2026-12-21), and a whole slot's build, with `base.yaml`'s apt,
Docker, the runner and an image, took 260 to 365 s on EC2. The log says how long each slot's contents took
(`the pool's contents are in, after <n> s`).

With `reset: "snapshot"`, the default, `run` doesn't apply the contents: every job boots the slot's clean snapshot,
as `build` made it, and a change to the contents takes a rebuild (see Upgrading). With `reset: "relaunch"`, every
launch installs the contents the config named when `run` started.

## GitHub token

runnerd needs a token that may register and remove the organization's self-hosted runners. It reads the token every
time it calls GitHub, and keeps none. A workstation uses a fine-grained personal access token, in its keychain or a
file. A Linux host in AWS gets an installation token of a GitHub App from `token_command` (below); a Linux host
without the App can use a fine-grained token in a file, as a test host does until its role may sign with the App's
key.

### A fine-grained token

A fine-grained personal access token, resource owner **your organization**, organization permission **Self-hosted
runners: Read and write**, nothing else. The account that creates it must have admin access to the organization:
GitHub refuses runner registration to anyone else, whatever the token's permissions. Keep the token on the host only.

- Mac, in the login keychain (`token_command` in `mac.json` reads it):

  ```bash
  /usr/bin/security add-generic-password -U -a "$USER" -s runnerd-github-token -w
  ```

- Windows, in a file only you and SYSTEM can open (`token_file` in `windows.json`). This makes
  `C:\ProgramData\runnerd` private, checks that it is, and only then asks for the token, without echoing it. If any
  step fails, it stops before the token is written:

  ```powershell
  & {
      $ErrorActionPreference = 'Stop'
      $dir = 'C:\ProgramData\runnerd'
      $me = [Security.Principal.WindowsIdentity]::GetCurrent().User
      $system = New-Object Security.Principal.SecurityIdentifier 'S-1-5-18'
      New-Item -ItemType Directory -Force -Path $dir | Out-Null
      # On the directory and what is created in it: you may change, SYSTEM may read, nothing is inherited.
      & 'C:\Windows\System32\icacls.exe' $dir /inheritance:r `
          /grant:r "*$($me.Value):(OI)(CI)M" "*$($system.Value):(OI)(CI)R"
      if ($LASTEXITCODE -ne 0) { throw "icacls failed (exit $LASTEXITCODE); the token was not stored" }
      $acl = Get-Acl -Path $dir
      $others = $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
          Where-Object { $_.IdentityReference -ne $me -and $_.IdentityReference -ne $system }
      if (-not $acl.AreAccessRulesProtected -or $others) { throw "$dir is not private; the token was not stored" }
      # A token file from before may carry other permissions. The token goes into a new file, which inherits the
      # directory's; if the old one can't be deleted, or the new one can't be created, this stops here.
      $file = "$dir\github-token"
      if (Test-Path -LiteralPath $file) { Remove-Item -Force -LiteralPath $file }
      New-Item -ItemType File -Path $file | Out-Null
      $token = Read-Host -AsSecureString -Prompt 'GitHub token'
      Set-Content -NoNewline -LiteralPath $file -Value (New-Object Net.NetworkCredential '', $token).Password
  }
  ```

- Linux, as root, in a file only root can read: the config then has `token_file`, `/etc/runnerd/github-token`, in
  place of `ec2.json`'s `token_command`. `read -s` doesn't echo the token, and the file exists with its permissions
  before the token goes into it:

  ```bash
  /usr/bin/install -d -m 0755 /etc/runnerd
  /usr/bin/install -m 0600 /dev/null /etc/runnerd/github-token
  read -r -s -p 'GitHub token: ' token && printf '%s' "$token" > /etc/runnerd/github-token
  unset token
  ```

runnerd reads the token every time it registers a runner, so a rotated token needs no restart: store the new one
with the same commands.

### A Linux host: the runner App's token

On a Linux host in AWS, `token_command` asks for an installation token of a GitHub App, each time runnerd calls
GitHub. GitHub's installation tokens expire after an hour, and runnerd keeps none. The host needs:

- **A GitHub App installed in the organization**, with the organization permission **Self-hosted runners: Read and
  write**, and nothing else.
- **The App's private key in AWS KMS**, as a signing key that signs with `RSASSA_PKCS1_V1_5_SHA_256`: the key never
  leaves KMS, and the App's JWT is signed there.
- **An instance role with `kms:Sign` on that key**, with that algorithm only. The key's own policy must let the role
  sign too. A job can't use the role: a slot can't reach the instance metadata service (see Security).

  ```json
  {
    "Effect": "Allow",
    "Action": "kms:Sign",
    "Resource": "<the key's ARN>",
    "Condition": {"StringEquals": {"kms:SigningAlgorithm": "RSASSA_PKCS1_V1_5_SHA_256"}}
  }
  ```

- **infrahouse-toolkit 2.75.0 or later on the host**, from InfraHouse's release repository, with the repository's key
  checked by its fingerprint before apt trusts it (Setup: Linux, step 5). Its `/usr/local/bin/ih-github
  runner-app-token` prints the token on its standard output and nothing else. On a failure it prints one line on its
  standard error and exits 1, or 2 for a wrong input.

`ec2.json`'s `token_command` runs it:

```json
"token_command": [
  "/usr/local/bin/ih-github",
  "runner-app-token",
  "--app-id",
  "<github_app_id>",
  "--kms-key-arn",
  "<github_app_kms_key_arn>",
  "--org",
  "infrahouse"
]
```

Put the App's ID in place of `<github_app_id>`, and the ARN of its key, or of the key's alias, in place of
`<github_app_kms_key_arn>`: the region is the ARN's. `--org` is the config's `org`. On a host that
terraform-aws-actions-runner's runnerd mode launches, the Puppet fact `runnerd` carries the three values,
`github_app_id`, `github_app_kms_key_arn` and `github_org_name`, and the host's Puppet role writes them into the
config.

Check, as root on the host, that the command works and prints no token. The command's output goes to `wc` alone, and
`pipefail` makes the line fail when the command does:

```bash
/bin/bash -o pipefail -c '/usr/local/bin/ih-github runner-app-token --app-id <github_app_id> \
    --kms-key-arn <github_app_kms_key_arn> --org <org> | /usr/bin/wc -c' && echo works
```

It must print a number above 1, the length of one line of output, and `works`: the command exited 0. The token itself
never shows, and its length varies: GitHub's installation tokens have no fixed length. If it prints a line of error,
then 0, and no `works`, the role can't sign with the key, or the App isn't installed in the organization: the line
says which.

runnerd gives the command 60 s each time, and kills it past them. When the command fails or runs out of time, the log
has its exit code and the end of its standard error, never its standard output, and the slot tries again a minute
later: once the role may sign again, the runners register without a restart.

## Setup: Mac

1. Install Multipass from <https://canonical.com/multipass/install>. It installs `/usr/local/bin/multipass`.

   runnerd runs on `/usr/bin/python3`, which comes with Apple's Command Line Tools, as does `/usr/bin/git`. If
   `/usr/bin/python3 --version` doesn't print a version, install them (`/usr/bin/xcode-select --install`) and try
   again.
2. Clone this repository to `~/runnerd` (a clone, so that it can be upgraded: see Upgrading), and set `org` in
   `mac.json`:

   ```bash
   /usr/bin/git clone https://github.com/infrahouse/runnerd.git "$HOME/runnerd"
   ```

3. Store the token (above).
4. Build the slots (takes several minutes; they build in parallel):

   ```bash
   /usr/bin/python3 "$HOME/runnerd/runnerd.py" build --config "$HOME/runnerd/mac.json"
   ```

5. Try it in the foreground, then stop it with Ctrl-C:

   ```bash
   /usr/bin/python3 "$HOME/runnerd/runnerd.py" run --config "$HOME/runnerd/mac.json"
   ```

6. Run it at login:

   ```bash
   /bin/mkdir -p "$HOME/Library/LaunchAgents"
   /usr/bin/python3 - "$HOME" <<'EOF'
   import plistlib, sys
   home = sys.argv[1]
   with open(f"{home}/runnerd/com.infrahouse.runnerd.plist", "rb") as template:
       agent = plistlib.load(template)
   # __HOME__ is replaced in the parsed values, not in the file's text: any home path works.
   agent["ProgramArguments"] = [arg.replace("__HOME__", home) for arg in agent["ProgramArguments"]]
   for key in ("StandardOutPath", "StandardErrorPath"):
       agent[key] = agent[key].replace("__HOME__", home)
   with open(f"{home}/Library/LaunchAgents/com.infrahouse.runnerd.plist", "wb") as agent_file:
       plistlib.dump(agent, agent_file)
   EOF
   /bin/launchctl bootstrap "gui/$(/usr/bin/id -u)" "$HOME/Library/LaunchAgents/com.infrahouse.runnerd.plist"
   ```

   Its log is `~/Library/Logs/runnerd.log`. While it runs, it keeps the Mac awake on AC power (`caffeinate -s`). A
   closed lid without an external display still puts the Mac to sleep.

## Setup: Windows

1. Turn on Hyper-V, in an elevated PowerShell, and restart Windows when it asks:

   ```powershell
   Enable-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V -All
   ```

   Then install Python, Git, and Multipass 1.17.2 from Canonical's installer, checked against the SHA-256 GitHub
   lists for it. If any step fails, the block stops:

   ```powershell
   & "$env:LOCALAPPDATA\Microsoft\WindowsApps\winget.exe" install --exact --id Python.Python.3.13 --scope machine
   & "$env:LOCALAPPDATA\Microsoft\WindowsApps\winget.exe" install --exact --id Git.Git --scope machine
   & {
       $ErrorActionPreference = 'Stop'
       $ProgressPreference = 'SilentlyContinue'  # Invoke-WebRequest's progress bar slows the download down
       $release = 'https://github.com/canonical/multipass/releases/download/v1.17.2'
       $msi = "$env:TEMP\multipass-1.17.2+win-win64.msi"
       Invoke-WebRequest -UseBasicParsing -Uri "$release/multipass-1.17.2%2Bwin-win64.msi" -OutFile $msi
       $sha256 = 'F4E5E1C0055D3A8C87DB14B28681A4980F131013C8CA6A751B28A4A956B0B837'
       if ((Get-FileHash -Algorithm SHA256 -LiteralPath $msi).Hash -ne $sha256) { throw "${msi}: wrong SHA-256" }
       $install = Start-Process -Wait -PassThru -FilePath "$env:SystemRoot\System32\msiexec.exe" `
           -ArgumentList '/i', "`"$msi`""
       if ($install.ExitCode -notin 0, 3010) { throw "the Multipass installer exited $($install.ExitCode)" }
   }
   ```

   Then, before building any slot, switch Multipass to its Hyper-V driver:

   ```powershell
   & 'C:\Program Files\Multipass\bin\multipass.exe' version
   & 'C:\Program Files\Multipass\bin\multipass.exe' set local.driver=hyperv
   & 'C:\Program Files\Multipass\bin\multipass.exe' get local.driver
   ```

   `version` must show 1.17.2, and the last command must print `hyperv`. Since 1.17, a new Multipass install on
   Windows uses the `hcs` driver, and `hyperv` is deprecated. runnerd needs `hyperv`: on Windows it manages the slots'
   VMs with Hyper-V's PowerShell cmdlets as well (save and resume off, Dynamic Memory, and turning the VMs off to bring
   back a stuck multipassd).

   Why 1.17.2, and not winget's `Canonical.Multipass`: Multipass 1.17.0 and earlier are open to
   [GHSA-pp54-9c8c-vp5g](https://github.com/canonical/multipass/security/advisories/GHSA-pp54-9c8c-vp5g) (an instance
   can make `multipass transfer -r` write anywhere you can), fixed in 1.17.1, and winget's catalog can lag Canonical's
   releases. A later release works too, as long as it still has the `hyperv` driver: change the version and the
   SHA-256 above, and check that `set local.driver=hyperv` still succeeds.

   The commands below don't assume where Python and Git are: each block that runs them reads it from the registry,
   where their installers record an install for all users (`--scope machine`). Python's `python.exe` is the value
   `ExecutablePath` of `HKLM:\SOFTWARE\Python\PythonCore\3.13\InstallPath`, and Git's `git.exe` is in the `cmd`
   folder of the value `InstallPath` of `HKLM:\SOFTWARE\GitForWindows`. If a key or its value is missing, or the file
   isn't there, the block stops before it runs anything, and says what is missing. Once runnerd's scheduled task
   exists (step 6), the blocks that run runnerd's Python take its path from the task instead.
2. Clone this repository to `C:\runnerd` (a clone, so that it can be upgraded: see Upgrading), and set `org` in
   `windows.json`:

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\GitForWindows'
       $dir = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).InstallPath
       $git = "$dir\cmd\git.exe"
       if (-not $dir -or -not (Test-Path -LiteralPath $git -PathType Leaf)) {
           throw "No git.exe in ${key} ('$dir'): install Git with --scope machine (setup step 1)"
       }
       & $git clone https://github.com/infrahouse/runnerd.git C:\runnerd
   }
   ```

3. Store the token (above).
4. Build the slots:

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\Python\PythonCore\3.13\InstallPath'
       $python = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).ExecutablePath
       if (-not $python -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
           throw "No python.exe in ${key} ('$python'): install Python 3.13 with --scope machine (setup step 1)"
       }
       & $python C:\runnerd\runnerd.py build --config C:\runnerd\windows.json
   }
   ```

5. Try it in the foreground, then stop it with Ctrl-C:

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\Python\PythonCore\3.13\InstallPath'
       $python = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).ExecutablePath
       if (-not $python -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
           throw "No python.exe in ${key} ('$python'): install Python 3.13 with --scope machine (setup step 1)"
       }
       & $python C:\runnerd\runnerd.py run --config C:\runnerd\windows.json
   }
   ```

6. Run it at boot, as you: Multipass instances belong to the user that created them. In an elevated PowerShell (it
   asks for your password):

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\Python\PythonCore\3.13\InstallPath'
       $python = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).ExecutablePath
       if (-not $python -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
           throw "No python.exe in ${key} ('$python'): install Python 3.13 with --scope machine (setup step 1)"
       }
       $user = "$env:USERDOMAIN\$env:USERNAME"
       $task = New-Object Xml.XmlDocument
       $task.Load('C:\runnerd\runnerd-task.xml')
       $ns = New-Object Xml.XmlNamespaceManager $task.NameTable
       $ns.AddNamespace('t', $task.DocumentElement.NamespaceURI)
       # As the elements' text, so that XML escapes them: a path such as C:\R&D\python.exe is fine.
       $task.SelectSingleNode('/t:Task/t:Principals/t:Principal/t:UserId', $ns).InnerText = $user
       $task.SelectSingleNode('/t:Task/t:Actions/t:Exec/t:Command', $ns).InnerText = $python
       # Save writes the encoding the declaration names: UTF-16, as in Task Scheduler's own exports.
       $task.FirstChild.Encoding = 'UTF-16'
       $task.Save("$env:TEMP\runnerd-task.xml")
       & 'C:\Windows\System32\schtasks.exe' /Create /F /TN runnerd /XML "$env:TEMP\runnerd-task.xml" /RU $user /RP *
       & 'C:\Windows\System32\schtasks.exe' /Run /TN runnerd
   }
   ```

   The task starts a minute after boot, without a logon, and restarts runnerd if it fails. Its log is
   `C:\runnerd\runnerd.log`. It runs the `python.exe` the block read from the registry: the task's command is that
   file's full path, and the Windows blocks in Upgrading that run runnerd's Python read it from there.

7. Keep the box from sleeping on AC, and keep Windows Update from restarting it whenever it likes:

   ```powershell
   & 'C:\Windows\System32\powercfg.exe' /change standby-timeout-ac 0
   ```

   Then set active hours in Settings → Windows Update → Advanced options. A restart fails the jobs in progress.

## Setup: Linux

For Ubuntu 24.04 on x86-64 with KVM: an EC2 instance, say. Run every command as root (`sudo -i`): the service runs as
root too.

1. Start from a fresh Ubuntu 24.04 instance of a type with nested virtualization, with a 60 GB volume: three built
   slots take about 12 GB, and each slot's disk can grow to the config's `disk` while a job runs.

   On EC2 the instance has to be launched with nested virtualization on: `--cpu-options NestedVirtualization=enabled`
   for `aws ec2 run-instances` (AWS CLI 2.33.21 or later), `CpuOptions.NestedVirtualization` in a launch template. In
   us-west-1, on 2026-12-11, these types had it: c7i, c7i-flex, c8i, c8i-flex, i7i, i7ie, m7i, m7i-flex, m8i,
   m8i-flex, r7i, r8i and r8i-flex. The example config ran on m7i-flex.xlarge.

   On the instance, this prints 0 when its vCPUs don't offer virtualization, and Multipass then can't start a slot:

   ```bash
   /usr/bin/grep -c -w -E 'vmx|svm' /proc/cpuinfo
   ```

2. Install Multipass and hold its refreshes, and install nftables and Git if the image doesn't have them:

   ```bash
   /usr/bin/cloud-init status --wait
   /usr/bin/snap wait system seed.loaded
   /usr/bin/snap install multipass
   /usr/bin/snap refresh --hold multipass
   /usr/bin/apt-get update
   /usr/bin/apt-get install -y nftables git
   /snap/bin/multipass version
   ```

   The first two commands wait until the instance's first boot has finished. The hold matters: snapd refreshes a
   snap whenever a new revision is out, and a refresh restarts multipassd under the running slots, on a version
   nobody tested here. With the hold, Multipass changes only when you refresh it (see Operating). runnerd was tested
   on Linux with Multipass 1.17.2 and its default driver, `qemu`. Multipass 1.17.0 and earlier are open to the
   advisory that Setup: Windows names. If `multipass version` fails right after the install, multipassd is still
   starting: run it again.

   A host that makes the slot image (see The slot image) needs `qemu-utils` too: its `/usr/bin/qemu-img` exports the
   image. A host that only makes its slots from an image doesn't.

   ```bash
   /usr/bin/apt-get install -y qemu-utils
   ```

3. Clone this repository to `/root/runnerd` (a clone, so that it can be upgraded: see Upgrading). Under root's home,
   because the Multipass snap reads a file such as `base.yaml` only from its user's home:

   ```bash
   /usr/bin/git clone https://github.com/infrahouse/runnerd.git /root/runnerd
   ```

4. Install the slots' firewall rules, their loader and the two units, and load the rules:

   ```bash
   /usr/bin/install -d -m 0755 /etc/runnerd
   /usr/bin/install -m 0644 /root/runnerd/linux/slots.nft /root/runnerd/linux/slots-bridge-name.nft \
       /root/runnerd/linux/slots-bridge-ports.nft /etc/runnerd/
   /usr/bin/install -m 0755 /root/runnerd/linux/runnerd-slot-rules /usr/local/sbin/runnerd-slot-rules
   /usr/bin/install -m 0644 /root/runnerd/linux/runnerd-slot-rules.service /root/runnerd/linux/runnerd.service \
       /etc/systemd/system/
   /usr/bin/systemctl daemon-reload
   /usr/bin/systemctl enable --now runnerd-slot-rules.service
   /usr/sbin/nft list table inet runnerd_slots
   /usr/sbin/nft list table bridge runnerd_slots
   ```

   Each `nft list` must print its table. From now on `runnerd-slot-rules.service` loads the rules at every boot,
   before Multipass starts: multipassd boots again the slots that were running when the host went down, before runnerd
   restores them, and no slot may run without the rules. Enabling the unit is what makes multipassd require it, as
   runnerd's unit does: if the rules don't load, neither starts, and no slot runs
   (`systemctl status runnerd-slot-rules.service` says why).

5. Install infrahouse-toolkit, which gets the runner App's token (see GitHub token), from InfraHouse's release
   repository, with the repository's key checked by its fingerprint before apt trusts it. The block stops at the first
   command that fails, and at a key file that holds anything but the one key it names, before apt trusts it:

   ```bash
   /bin/bash -euo pipefail <<'EOF'
   expected=F251F649638B680236DCF9BB8FF1CE88CA0D5F6D
   key=$(/usr/bin/mktemp)
   /usr/bin/curl --fail --silent --show-error --location --output "$key" \
       https://release-noble.infrahouse.com/DEB-GPG-KEY-release-noble.infrahouse.com
   listing=$(/usr/bin/gpg --batch --show-keys --with-colons "$key")
   primaries=$(printf '%s\n' "$listing" | /usr/bin/awk -F: '$1 == "pub" {n++} END {print n + 0}')
   fingerprint=$(printf '%s\n' "$listing" | /usr/bin/awk -F: '$1 == "fpr" {print $10; exit}')
   if [ "$primaries" != 1 ] || [ "$fingerprint" != "$expected" ]; then
       echo "the key has $primaries primary keys, the first $fingerprint; expected one, $expected" >&2
       exit 1
   fi
   /usr/bin/install -d -m 0755 /etc/apt/keyrings
   /usr/bin/gpg --dearmor < "$key" > /etc/apt/keyrings/infrahouse-release.gpg
   /usr/bin/chmod 0644 /etc/apt/keyrings/infrahouse-release.gpg
   /usr/bin/rm -f "$key"
   printf '%s\n' 'Types: deb' 'URIs: https://release-noble.infrahouse.com/' 'Suites: noble' 'Components: main' \
       'Signed-By: /etc/apt/keyrings/infrahouse-release.gpg' > /etc/apt/sources.list.d/infrahouse-release.sources
   /usr/bin/apt-get update
   /usr/bin/apt-get install -y infrahouse-toolkit
   version=$(/usr/bin/dpkg-query --show --showformat '${Version}' infrahouse-toolkit)
   /usr/bin/dpkg --compare-versions "$version" ge 2.75.0 || {
       echo "infrahouse-toolkit $version: runnerd needs 2.75.0 or later" >&2
       exit 1
   }
   EOF
   ```

   Then write the host's config:

   ```bash
   /usr/bin/install -m 0644 /root/runnerd/ec2.json /etc/runnerd/runnerd.json
   ```

   In `/etc/runnerd/runnerd.json`, set `org`, and set `host`, which names the slots and their runners: no two hosts
   of the organization may share it. Leave `runner_prefix` out: it's for hosts booted from an image that carries built
   slots (see What goes where on a Linux host). In `token_command`, put the App's ID and its key's ARN in place of the
   placeholders, and the organization after `--org`. Then check the command (GitHub token, above): it must print a
   number and `works`. A host without the App stores a fine-grained token instead (GitHub token, above), and its
   config has `token_file` in place of `token_command`. The config's `apt_repositories`, `packages` and
   `prepull_images` are what the next step installs in the slots (see Slot contents).

6. Build the slots (takes several minutes; they build in parallel):

   ```bash
   /usr/bin/python3 /root/runnerd/runnerd.py build --config /etc/runnerd/runnerd.json
   ```

7. Check that this Multipass names its bridge, and a VM's port on it, as the firewall rules expect: a bridge named
   `mpqemubr...` and a port named `tap-...`. The snap you installed may be newer than the 1.17.2 the rules were tested
   with, and under other names they would filter nothing. The check launches a VM of its own, which has run no job,
   with a new name each run (`runnerd-names-<8 hex digits>`). It finds the one bridge port that the launch added and
   that forwards, and deletes the VM. The slots' ports don't count: Multipass keeps a stopped VM's port on the bridge,
   down.

   ```bash
   /root/runnerd/linux/runnerd-check-names
   ```

   It must say `the names are those the slots' firewall rules expect`, and exit 0. If it fails, stop here and don't
   start the service: it says what it found. It deletes no VM but the one its launch made: if it says it left a VM (a
   delete that failed, or a launch that didn't succeed), it names it. Look at that VM, and delete it
   (`multipass delete --purge <its name>`) before you go on, so that no image is made with it.

8. Start the service, now and at every boot, and follow its log until every slot has registered a runner and reports
   `Listening for Jobs`:

   ```bash
   /usr/bin/systemctl enable --now runnerd.service
   /usr/bin/journalctl --unit runnerd.service --follow
   ```

   runnerd's log is in the journal. To try runnerd in the foreground first, run
   `/usr/bin/python3 /root/runnerd/runnerd.py run --config /etc/runnerd/runnerd.json`, and stop it with Ctrl-C.

9. Reboot once, and check that everything comes back by itself:

   ```bash
   /usr/bin/systemctl reboot
   ```

   After the boot, all three units must be `active`, and the journal must show the rules' unit finished before
   multipassd started:

   ```bash
   /usr/bin/systemctl is-active runnerd-slot-rules.service snap.multipass.multipassd.service runnerd.service
   /usr/bin/journalctl --boot --output short-monotonic --unit runnerd-slot-rules.service \
       --unit snap.multipass.multipassd.service | /usr/bin/head -n 20
   ```

### What goes where on a Linux host

The two units and the loader name these paths, and nothing in them is filled in per host. An image can carry all of
it, with the built slots (Multipass keeps them under `/var/snap/multipass/common/data/multipassd`), apart from the
config and the token: `build` needs a config, but never reads the token or runs `token_command`.

| In the repository | On the host | Mode |
| --- | --- | --- |
| the clone, with `runnerd.py`, `base.yaml` and `slot.yaml` | `/root/runnerd/` | |
| `linux/slots.nft` | `/etc/runnerd/slots.nft` | 0644 |
| `linux/slots-bridge-name.nft` | `/etc/runnerd/slots-bridge-name.nft` | 0644 |
| `linux/slots-bridge-ports.nft` | `/etc/runnerd/slots-bridge-ports.nft` | 0644 |
| `linux/runnerd-slot-rules` | `/usr/local/sbin/runnerd-slot-rules` | 0755 |
| `linux/runnerd-check-names` | `/root/runnerd/linux/runnerd-check-names`, run from the clone | 0755 |
| `linux/runnerd-slot-rules.service` | `/etc/systemd/system/runnerd-slot-rules.service` | 0644, enabled |
| `linux/runnerd.service` | `/etc/systemd/system/runnerd.service` | 0644, enabled |
| `ec2.json`, as the example | `/etc/runnerd/runnerd.json` | 0644 |
| | `/usr/local/bin/ih-github`, a link the `infrahouse-toolkit` package (2.75.0 or later) installs | |
| | `/etc/apt/keyrings/infrahouse-release.gpg`, the release repository's key, checked by its fingerprint | 0644 |
| | `/etc/apt/sources.list.d/infrahouse-release.sources`, which names that key in `Signed-By` | 0644 |
| | `/etc/runnerd/github-token`, while the config has `token_file` | 0600 |
| | `/usr/bin/qemu-img`, of the package `qemu-utils`, on a host that makes the slot image | |
| | the slot image, on a host that makes it or makes its slots from it: a file the Multipass snap can read | |
| | runnerd's log: the journal, unit `runnerd.service`, identifier `runnerd` | |

- The clone is under root's home because the Multipass snap reads a file such as `base.yaml` only from its user's
  home. The config isn't beside `base.yaml`, so its `cloud_init` is the full path, `/root/runnerd/base.yaml`; for
  slots made from the slot image, `/root/runnerd/slot.yaml`.
- The slot image has no path of runnerd's own: `slot-image` writes it where `--output` says, and a config names it in
  `image`. The snap must be able to read it there: the test on EC2 kept it in
  `/var/snap/multipass/common/slot-cache/` (see The slot image).
- Both units have to be enabled, not only installed. `systemctl enable runnerd-slot-rules.service` links the unit into
  `multi-user.target.wants` and into `snap.multipass.multipassd.service.requires`: the second link is what keeps
  multipassd from starting when the rules don't load.
- An image that carries a Multipass has to have passed the setup's step 7 with it: `runnerd-check-names` exited 0.
- The config that `run` reads must name the slots that `build` built: the same `host` and `slots`. `cpus`, `memory`,
  `disk`, `image`, `cloud_init`, `apt_repositories`, `packages` and `prepull_images` matter only when a slot is
  launched: at `build`, and for every job with `reset: "relaunch"`.
- Hosts booted from one image all have that image's slots, and Multipass can't rename an instance. So each host's
  config keeps the `host` that the slots were built under, and sets `runner_prefix` to something no other host has: on
  EC2, the instance's ID, which InfraHouse's Puppet role for these hosts writes. Without it, the hosts' runners share
  one name, and each host removes the others' runners as leftovers of its own.
- The slots' contents are in the built slots: `build` installs them, from the config it reads. So an image that
  carries the built slots is built with the pool's config, its `apt_repositories`, `packages` and `prepull_images` as
  the pool's hosts are to have them. With `reset: "snapshot"`, as in `ec2.json`, `run` doesn't apply them: a host
  serves its slots as they were built, whatever contents its own config names. With `reset: "relaunch"`, every launch
  installs the contents of the config `run` read.
- `ih-github` is the host's, to get the token; a slot never has the token, or anything that gets one.

## The slot image

A Linux host can make its slots from one image file, in place of building each of them from `base.yaml`. Built from
`base.yaml`, a host's slots take about 5 minutes, and every host of a pool downloads the same packages. Made from an
image of one built slot, three slots took 76 s. So one host of a pool makes the image, and the others make their
slots from the same file.

runnerd makes the image, names it, and makes slots from it. It doesn't share the file: where the hosts of a pool keep
it, and which of them makes it, is up to what sets the hosts up.

- `runnerd.py slot-image --config <file> --output <file>` makes the image: it builds one slot, cleans it, and exports
  its disk to the output. On Linux only, as root, one run at a time on a host. No other command takes `--output`.
- `runnerd.py slot-image-id --config <file>` prints the ID of the image that config asks for: a SHA-256 of what goes
  into the image. Hosts that share an image name it by this ID.

The numbers here are from EC2, on 2026-12-24: an m7i-flex.xlarge, Multipass 1.17.2, `ec2.json`'s 16 packages, and the
recipe run as a script, before `slot-image` had it.

### Making the image

The config that makes the image is one `build` would take: `image` and `cloud_init` (Ubuntu's `noble` and
`base.yaml`), `cpus`, `memory`, `disk`, and the contents (`apt_repositories`, `packages` and `prepull_images`).
`slot-image` builds one slot from it, whatever `slots` says, and names the slot `runnerd-slot-image`, whatever `host`
says: no pool has a slot of that name, since a pool's slots end in a number. The config doesn't load without `org`,
`labels` and one of `token_file` and `token_command`, but `slot-image` uses none of them, and never reads the token.

- `disk` is the smallest disk a slot made from the image can have. On EC2 the image was made with `15G`, of which
  the slot used 4.3 GB, and slots of 30 GB and 80 GB were made from it.
- `cpus` and `memory` are for the one slot, which is built alone: it can have all of the host's vCPUs. They aren't
  part of the image.

The host needs Multipass, as for `build`, and `qemu-utils` (Setup: Linux, step 2). The output goes where the Multipass
snap can read it, since slots are launched from it: under `/var/snap/multipass/common/`. Its directory must exist:

```bash
/usr/bin/install -d -m 0755 /var/snap/multipass/common/slot-cache
/usr/bin/python3 /root/runnerd/runnerd.py slot-image --config <the config that makes the image> \
    --output /var/snap/multipass/common/slot-cache/slot.qcow2
```

What it does, in this order. Every wait is bounded, and a run ends within 3540 s (59 minutes), whatever hangs. On
EC2 the recipe took about 4 minutes.

1. It deletes a `runnerd-slot-image` that an earlier run left: 150 s at most. No other instance is touched.
2. It builds the slot as `build` does on Linux (see Operating): a hung launch is looked into and tried once more, and
   the contents are checked. Then it stops the slot. It takes no snapshot. 1800 s at most; 187 s on EC2.
3. It boots the slot once more, which also shows that the slot boots, and cleans it (below): 630 s at most.
4. It stops the slot. If the slot doesn't stop in 120 s, it is forced off, which is safe after the clean-up's sync,
   and the log says so. Nothing boots it again. 240 s at most; 17 s on EC2, with the boot and the clean-up.
5. It exports the slot's disk with `/usr/bin/qemu-img`, as a zstd-compressed qcow2, to a new file of its own,
   `<output>.<8 hex digits>.partial`, beside the output: 600 s at most. On EC2 a disk that used 4.3 GB made a file of
   1.68 GB in 29 s.
6. It deletes the slot, 120 s at most, and then renames the file to the output.

One `slot-image` runs at a time on a host, whatever the outputs: every run builds the same instance, and two at once
would delete each other's slot, or export it uncleaned. A run holds a lock from before step 1 until its image has its
name (flock on `/run/runnerd-slot-image.lock`). A second run doesn't wait: it exits 1 at once, and has touched nothing.
The lock goes with the process that holds it, however that ends, so there is never one to clear.

The exit code is 0 only when the image is there. A step that fails ends the run with exit code 1:

- No file has the output's name, unless an earlier run left one, which is untouched: the output gets its name only
  once the image is whole, its bytes are on the disk, and the slot is deleted.
- The run's own file beside the output is removed. A run never writes to, publishes or removes a file that it didn't
  create: not one an earlier run left, and not a link. `qemu-img` is given the file as the run has it open, not the
  file's path, so a path that names something else by then is never written through; and what is renamed is the
  run's file, or nothing. A run that is killed leaves its `.partial` file, which nothing reads: remove it.
- The slot is left as it is, to be looked into, as `build` leaves one: `multipass list` says whether it is there,
  and `multipass exec runnerd-slot-image -- <command>` boots it and runs a command in it. The next `slot-image` deletes
  it first.
- Two failures leave no slot. A launch that hung twice: `build`'s way is to look into the slot, log what it found,
  and delete it. And the rename of step 6, on a full disk, say: the slot is deleted by then, and the log says so.
- The log says which step failed and why, and for a run that succeeds, how long each step took and the image's size.

What `slot-image` refuses, it refuses before it builds anything. First, before it reads the config or opens its
log, so that nothing is written, and it says so on standard error:

- a host that isn't Linux, or a user that isn't root;
- an output, or a log, that names no file (it ends in a slash, or in `.` or `..`), or whose directory isn't there.
  The directory is the one the file system finds, links followed as they come: where `d/link` is a link,
  `d/link/../out` is not `d/out`, and where `d/missing` isn't there, `d/missing/../out` is no file at all. Each path
  is resolved once, and the result is what is compared, opened and renamed;
- a `--log` or a `--config` that names the image's file, as the same path, as another spelling of it, or as a link
  to it: the log would be written into the image, and the image would replace the config.

Then, with the config read, and in its log:

- an output that is the config's cloud-init file or the lock's file, by the same test;
- an output whose name is a directory's, a device's, a pipe's or a socket's. One that is a link is replaced itself,
  not what it leads to;
- a host without `/usr/bin/qemu-img` (it names the package), and a cloud-init file it can't read;
- a host where another `slot-image` holds the lock.

Two scripts run in the slot, and each can reach it empty or cut short and still exit 0: an empty file runs without
an error. So for the image, each must also say that it ran to its end, as the last line it printed, whole. A line
ends at a line feed, and nothing else: a line that only ends like the one expected doesn't count.

- The script that installs the contents: `runnerd-slot-contents: the pool's contents are in`. `build` and `run` go by
  its exit code, as before: only the image, which other hosts take for one that has the contents, asks for the line.
- The clean-up (`SLOT_CLEAN_SCRIPT` in `runnerd.py`), which runs as root. It waits for the boot's own cloud-init, then
  removes what must differ between slots or must not be shared, syncs the disk and trims it. It reaches the slot on
  `multipass transfer`'s standard input, as runnerd's other scripts do. runnerd takes the slot for cleaned only if the
  script exited 0 and the last line it printed is `runnerd-slot-clean: cleaned`: an uncleaned image is never exported.

### What the image holds

- All that `base.yaml` sets up: Ubuntu's updates as of the build, Docker, and the runner, unconfigured.
- Whatever the config's contents put in it: the packages, the apt repositories with their keyrings, and the pre-pulled
  images. An image is as private as its contents: one that pre-pulls a private image holds that image.
- No GitHub token: `slot-image` never reads the token, and no slot ever has it.
- No key and no identity of the slot it was made from. The clean-up removes the SSH host keys, the keys that may log
  in (root's and the default user's `authorized_keys`), the machine ID, the random seed, Docker's engine ID,
  cloud-init's state with its network and SSH settings, and the logs. It also removes the packages apt had downloaded.
  Each slot made from the image gets its own at its first boot.
- Nothing that names the host or its pool: the slot's name is fixed, and the config's `host`, `org`, `labels` and
  token settings never reach a slot when it is built.

### Slots from the image

A host makes its slots from the image with `build`, as it makes them from `base.yaml`. Its config differs in this:

```json
"image": "file:///var/snap/multipass/common/slot-cache/slot.qcow2",
"cloud_init": "/root/runnerd/slot.yaml",
"disk": "30G"
```

- `image` is the image's file, as a `file://` URL.
- `cloud_init` is `slot.yaml`, which installs nothing. Without it, Multipass's own cloud-init data has every slot
  install a package at its first boot, and the image already has all that `base.yaml` sets up.
- No `apt_repositories`, `packages` or `prepull_images`: the image has them. Named here, `build` would install them
  in every slot again.
- `disk` is no smaller than the `disk` the image was made with. `cpus`, `memory`, `slots`, `host`, `labels` and the
  token's settings are the host's own.

Everything else is as for any slots: the clean snapshot, `run`, the firewall rules, and `runner_prefix` for hosts
whose slots share their names.

### The image's ID

`slot-image-id` prints one line, 64 hex digits, and nothing else on its standard output: its log, with `--debug` too,
goes to its standard error, or to `--log`'s file. It reads the config and the cloud-init file, and needs no Multipass,
no root and no network. Two hosts that print the same ID ask for the same image.

The ID changes with everything that decides what is in the image:

- the cloud-init file's bytes, and so `base.yaml`'s runner version;
- `image` and `disk`;
- the contents: `apt_repositories`, `packages` and `prepull_images`;
- the script that installs the contents, the clean-up, and how the disk is exported: an upgrade of runnerd that
  changes one of them asks for a new image;
- the machine's architecture.

It doesn't change with `host`, `runner_prefix`, `slots`, `cpus`, `memory`, `labels`, `org` or the token's settings, nor
with the order of the config's keys or its white space. Values count as they are written: `15G` and `15GB` are two
IDs, and so are the same packages in another order. The ID covers what is asked for, not the versions the packages had
on the day of the build: an image gets newer packages when it is made again. `--debug` logs the document that the ID
is the SHA-256 of, which shows where two hosts differ.

## Operating

- `runnerd.py status --config <host>.json` shows the slots.
- Stopping `run`: the first Ctrl-C or SIGTERM drains it (idle runners are deregistered, busy ones finish their job).
  A second one stops it at once, without waiting for a slot that is restoring, booting or stopping its VM. It doesn't
  stop the VMs, though, and ending runnerd's `multipass exec` sessions doesn't end the runners in them: a job in
  progress can run on, unwatched, until the next `run` stops and restores every slot before it serves. On Windows,
  `schtasks /End /TN runnerd` stops it at once, the same way. On the Mac,
  `launchctl bootout "gui/$(id -u)/com.infrahouse.runnerd"` drains it and keeps launchd from starting it again, as
  `KeepAlive` does after any other exit; busy runners get the plist's `ExitTimeOut` (600 s).
- On Linux, `systemctl stop runnerd.service` drains it: systemd sends SIGTERM to runnerd alone, and never kills it
  while a job runs. The command returns once the busy runners' jobs have finished, however long they take, and
  `systemctl stop --no-block runnerd.service` returns at once. To stop without waiting for the jobs, send the second
  SIGTERM: `systemctl kill --kill-whom=main --signal=SIGTERM runnerd.service`. Stopping or restarting multipassd or
  `runnerd-slot-rules.service` stops runnerd first, the same way: its unit requires both. Stopping or restarting
  `runnerd-slot-rules.service` then stops multipassd too, which requires it. So to load the rules again, run
  `/usr/local/sbin/runnerd-slot-rules`, and leave the unit alone. A reboot or a shutdown of the host drains runnerd as
  a stop does, except that systemd forces one that takes over 30 minutes, whatever still runs. runnerd's log is the
  journal's: `journalctl --unit runnerd.service`.
- On Linux, Multipass changes only when you refresh it, since the setup holds the snap's refreshes. To move to a new
  Multipass: stop runnerd, and run `snap refresh multipass` (naming the snap refreshes it in spite of the hold, which
  stays). Then, before you start runnerd, run `/root/runnerd/linux/runnerd-check-names` (the setup's step 7): the
  firewall rules go by the names Multipass gives its bridge and its ports (see Security). Start runnerd only if it
  exits 0, and once `systemctl show snap.multipass.multipassd.service --property Requires` still lists
  `runnerd-slot-rules.service` (`systemctl reenable runnerd-slot-rules.service` puts it back if not).
- Rebuild the slots (`build --force`, with runnerd stopped) when GitHub releases a new runner (bump the version and
  both SHA-256s in `base.yaml` first), when the config's contents change, and once a month for Ubuntu's security
  updates. Between rebuilds every job
  boots the same snapshot, so its packages get no newer. A runner that is behind updates itself at the start of every
  job, which costs time. Upgrading runnerd itself is below.
- `reset: "relaunch"` in the config deletes and relaunches a slot from `base.yaml`, and installs the config's contents
  in it, for every job, instead of restoring the snapshot. It's slower (minutes per job). Use it only if the host's
  Multipass can't snapshot.
- `runnerd.py destroy --config <host>.json` deletes the slots.
- runnerd removes only runners under its config's `runner_prefix` (or `host`, without one). So nothing of runnerd's
  removes those a host left under an earlier `runner_prefix`, or those of a host that is gone without draining.
  - Stop runnerd before you change `runner_prefix`, and let it drain: it then leaves no runner. An idle one left online
    can take a job, which ends when the next `run` restores its slot.
  - Once its slot is restored, or its host is gone, such a runner is offline and takes no job, and GitHub removes it in
    the end. Its [documentation][remove-runners] (read 2026-12-21) says that an ephemeral runner is removed after more
    than 1 day without a connection, and a self-hosted runner after more than 14 days; and that a just-in-time runner,
    as runnerd's are, is removed if it never runs a job, without saying when.
  - To remove them at once, list the runners under the old name, as an organization owner whose `gh` has the
    `admin:org` scope, or with `GH_TOKEN` set to a token as in GitHub token:

    ```bash
    PREFIX='<old runner_prefix>' gh api --paginate 'orgs/<org>/actions/runners?per_page=100' --jq '
        .runners[] | select((.name | capture("^(?<prefix>.+)-[0-9]+-[0-9a-f]{8}$").prefix) == env.PREFIX)
        | [.id, .name, .status, .busy] | @tsv'
    ```

    One that is online still runs in a slot somewhere: find out where first. Remove each of the others by its ID, the
    first column. GitHub can refuse one that it still reports busy: try again later.

    ```bash
    gh api --method DELETE 'orgs/<org>/actions/runners/<id>'
    ```

[remove-runners]: https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/remove-runners

What runnerd does on its own, and logs:

- At start, runnerd removes this host's runners from an earlier run, which a run that was stopped at once, crashed or
  lost power left registered. It knows them by their name alone: `<runner_prefix>-<n>-<8 hex>`, `<n>` the slot's
  number (`<host>-<n>-<8 hex>` without a `runner_prefix`). One that GitHub doesn't report busy goes at once, online
  or offline, so that no job reaches it before its slot is restored. A busy one goes once runnerd has restored its
  slot, which ends it, or once GitHub no longer reports it busy. If GitHub refuses a removal, or doesn't answer,
  runnerd logs it and tries again a minute later, or as soon as a slot is restored; no slot waits for it. Once it has
  removed every leftover it found, runnerd asks GitHub again, and stops when GitHub lists none. If GitHub can't be
  reached at start, runnerd asks again every minute, and leaves alone the runners it has registered by then. A drain
  stops the removal; the next start takes it up again.
- On Linux, before anything else, `run` checks that the host's firewall rules for the slots are loaded as they ship.
  It asks `nft` for the kernel's ruleset (`nft --json list ruleset`, which takes root) and holds both tables
  (`inet runnerd_slots` and `bridge runnerd_slots`) against what their files define: the table, with no flags (a
  dormant table filters nothing); the set of private ranges, with its five prefixes; each chain, with its hook,
  priority and policy; and in each chain the file's rules, in order, match for match and verdict for verdict, and no
  others. The rule between slots may be either file's. If anything is missing or differs, or `nft` can't say, runnerd
  logs what (`starting no slot: the slots' firewall rules aren't loaded as they ship: no table bridge runnerd_slots`,
  say), starts no slot, and exits 1. systemd starts it again 30 s later, so it serves once the rules are back:
  `/usr/local/sbin/runnerd-slot-rules` loads them, and can be run at any time. runnerd reads a rule as nftables 1.0.9,
  Ubuntu 24.04's, lists it, and refuses rules that an nft lists otherwise. The check is made when `run` starts, not
  while it serves. runnerd never loads the rules itself, and a Mac or a Windows host has none to check.
- On Windows, before any slot starts, runnerd asks multipassd for one `multipass list`, and gives it 60 s. If it
  doesn't answer in that time, runnerd recovers it at once: it ends multipassd, turns the slots' VMs off in Hyper-V,
  and starts the service again. Without the check, each slot's first command would wait its own 120 s, one slot after
  another, before three timeouts in a row brought the recovery. If multipassd still doesn't answer after the recovery,
  the slots start all the same, and their timeouts bring the next recovery, 10 minutes after this one at the earliest.
- When the `multipass exec` session to a runner ends, runnerd asks the slot whether the runner still runs (whether
  the `run.sh --jitconfig` that runnerd started is still a process there) before it restores the slot. A session
  that dropped (multipassd restarting, say) while the job goes on is followed again ("following it again" in the
  log). A slot whose VM has booted since runnerd started the runner has no runner left, whatever brought the VM back
  up (a recovery, `multipass exec`, a job that rebooted it): runnerd reads the VM's boot ID
  (`/proc/sys/kernel/random/boot_id`) before it starts a runner, and the runner starts only in that boot. When the
  boot ID has changed by the time runnerd asks, the slot restores at once ("has booted since its runner started" in
  the log). Until multipass can answer, the slot waits and asks again every minute; it never restores a slot on a
  guess, nor because GitHub no longer lists the runner, nor because a recovery turned its VM off: it asks the VM as
  it is then. On Windows, when multipass can't say how a slot's VM is (Unknown, or `multipass list` failing, as a
  recovery can leave it), Hyper-V is asked, and a VM that is off runs no runner.
- A slot that multipass reports Unknown, Suspended or Starting, as a multipassd recovery on Windows can leave it, or
  one that doesn't stop gracefully, is forced off (`multipass stop --force`, Multipass 1.14 or later) before it's
  restored. `build` never forces: the clean snapshot must come from a clean shutdown.
- On Linux, `build` gives each slot's launch, cloud-init and ready check 480 s in all. On EC2, one launch in 24 hung
  with the host idle, and building that slot again alone worked. So a slot whose launch hangs past the 480 s is
  looked into in the log (`multipass list` and `info`, its qemu process, what multipassd's journal says about it,
  cloud-init's status if the slot answers), deleted, and launched again, with 360 s, once the other slots have
  launched and before any of them installs the config's contents: nothing else launches or installs meanwhile. If it
  hangs again, `build` deletes it, names it, and exits 1 at once: the slots that have launched are deleted unbuilt
  rather than finished, and the next `build` builds them. Otherwise every slot that has launched installs the
  contents, with 600 s of their own (see Slot contents), and is stopped and snapshotted. Every other wait of a build on
  Linux is bounded too (a `multipass list` 30 s, a stop or a snapshot 90 s, a delete 120 s), whatever hangs. A slot
  that hangs twice is named within 1260 s (21 minutes) of the start, and `build` exits 1 within 1470 s (under 25
  minutes), whatever the other slots' launches do. With no hang, `build` ends within 1440 s (24 minutes); when a slot's
  second launch works, within 2040 s (34 minutes), the most a build takes. Only a hang is tried again: a launch that
  fails (a cloud-init error, no ready marker, a wrong fingerprint on Docker's key) fails the build as before, and so do
  contents that fail or run out of their time; the other slots are built all the same, and the log has the cause. If
  the delete fails or takes over 120 s, the log says the slot may be left half-deleted: delete it
  (`/snap/bin/multipass delete --purge <slot>`) before the next `build`, which takes a slot that exists for built. On
  the Mac and Windows, a launch and the contents still get 30 minutes each, every other command the time it had, and a
  hang fails the build.
- If a slot stops on an error runnerd can't retry, `run` drains the other slots and exits 1, with the traceback in
  the log; launchd, the scheduled task or systemd starts it again.

## Upgrading

An upgrade is a `git pull` of `main` in the clone the setup made, with runnerd stopped. A copy that isn't a clone (a
ZIP download, say) can't pull: stop runnerd, clone the repository next to it, carry your config over, and swap the two
folders. The steps below are for a Mac and for Windows. A Linux host's are at the end (Upgrading a Linux host).

1. Fetch, and see what the upgrade would change:

   ```bash
   /usr/bin/git -C "$HOME/runnerd" fetch
   /usr/bin/git -C "$HOME/runnerd" log --oneline HEAD..origin/main
   /usr/bin/git -C "$HOME/runnerd" diff --stat HEAD origin/main
   ```

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\GitForWindows'
       $dir = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).InstallPath
       $git = "$dir\cmd\git.exe"
       if (-not $dir -or -not (Test-Path -LiteralPath $git -PathType Leaf)) {
           throw "No git.exe in ${key} ('$dir'): install Git with --scope machine (setup step 1)"
       }
       & $git -C C:\runnerd fetch
       & $git -C C:\runnerd log --oneline HEAD..origin/main
       & $git -C C:\runnerd diff --stat HEAD origin/main
   }
   ```

   The files that change say what else the upgrade takes:

   | Changed | Also |
   | --- | --- |
   | `base.yaml` | Rebuild the slots (step 4). |
   | `mac.json` or `windows.json`, which you edited | Keep your settings (step 3). |
   | `apt_repositories`, `packages` or `prepull_images` in your config | Rebuild the slots (step 4). |
   | `com.infrahouse.runnerd.plist` or `runnerd-task.xml` | Install it again (step 6 of the setup) after step 4. |

   Anything else, `runnerd.py` included, needs only steps 2, 3 and 5.

   `base.yaml` used to pre-pull `postgres:18`; the config's `prepull_images` does now, and `mac.json` and
   `windows.json` name it. A host whose config doesn't name `postgres:18` (one that keeps its own config without the
   new key, say) loses it at its next `build --force`; with `reset: "relaunch"`, at the next launch once runnerd starts
   again (step 5), with no rebuild. Add `"prepull_images": ["postgres:18"]` to keep it.

2. Stop runnerd.

   On the Mac, this drains it: idle runners are deregistered, busy ones finish their job (up to 600 s):

   ```bash
   /bin/launchctl bootout "gui/$(/usr/bin/id -u)/com.infrahouse.runnerd"
   ```

   Past the 600 s, launchd kills runnerd. A job still running then goes on in its slot, unwatched, until it ends, or
   until the slot is rebuilt (step 4) or restored by the start in step 5. If the job ends first, its one-job runner
   goes with it; if not, the start in step 5 removes the runner once it has restored the slot (see What runnerd does
   on its own).

   On Windows, `schtasks /End` stops runnerd at once, without a drain, and turning the slots off then fails a job in
   progress. First check that the host's runners are idle: the organization's settings list them, with their status,
   under Actions → Runners. Then, in an elevated PowerShell, stop runnerd and turn the slots' VMs off. A stopped
   runnerd leaves its runners registered and listening in the slots; turning the slots off keeps GitHub from handing
   one of them a job that the next start would kill. Hyper-V turns them off rather than `multipass stop` shutting them
   down: the next start restores every slot from its clean snapshot (or, with `reset: "relaunch"`, launches it anew)
   before it serves, so a clean shutdown buys nothing, and `multipass stop` hangs when multipassd does (see step 4):

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       & 'C:\Windows\System32\schtasks.exe' /End /TN runnerd
       if ($LASTEXITCODE -ne 0) { throw "schtasks /End exited $LASTEXITCODE" }
       $config = Get-Content -Raw -LiteralPath C:\runnerd\windows.json | ConvertFrom-Json
       $slots = 1..$config.slots | ForEach-Object { "$($config.host)-$_" }
       Get-VM -Name $slots | Where-Object State -ne 'Off' | Stop-VM -TurnOff -Force
       Get-VM -Name $slots | Select-Object Name, State
   }
   ```

   GitHub shows those runners offline a minute or two later, and they take no jobs. The start in step 5 removes them
   at once: at start, runnerd removes an idle runner from an earlier run whether GitHub shows it online or offline
   (see What runnerd does on its own).

3. Pull:

   ```bash
   /usr/bin/git -C "$HOME/runnerd" pull --ff-only
   ```

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\GitForWindows'
       $dir = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).InstallPath
       $git = "$dir\cmd\git.exe"
       if (-not $dir -or -not (Test-Path -LiteralPath $git -PathType Leaf)) {
           throw "No git.exe in ${key} ('$dir'): install Git with --scope machine (setup step 1)"
       }
       & $git -C C:\runnerd pull --ff-only
   }
   ```

   If git refuses because your changes to the config "would be overwritten by merge", it has changed nothing. Set
   your changes aside, pull, and bring them back:

   ```bash
   /usr/bin/git -C "$HOME/runnerd" stash
   /usr/bin/git -C "$HOME/runnerd" pull --ff-only
   /usr/bin/git -C "$HOME/runnerd" stash pop
   ```

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $key = 'HKLM:\SOFTWARE\GitForWindows'
       $dir = (Get-ItemProperty -ErrorAction Ignore -LiteralPath $key).InstallPath
       $git = "$dir\cmd\git.exe"
       if (-not $dir -or -not (Test-Path -LiteralPath $git -PathType Leaf)) {
           throw "No git.exe in ${key} ('$dir'): install Git with --scope machine (setup step 1)"
       }
       & $git -C C:\runnerd stash
       & $git -C C:\runnerd pull --ff-only
       & $git -C C:\runnerd stash pop
   }
   ```

   If `stash pop` reports a conflict, the config has conflict markers in it, and runnerd can't read it: edit it to
   keep your settings and the new ones, then `git reset -q` and `git stash drop`. `git pull --autostash` is no
   shortcut here: when it conflicts, it leaves the markers in the config and exits 0 all the same.

4. If `base.yaml` or your config's contents changed, rebuild the slots. On Windows, the block reads the path of the
   Python that runs runnerd from the scheduled task (setup step 6), and builds with it:

   ```bash
   /usr/bin/python3 "$HOME/runnerd/runnerd.py" build --force --config "$HOME/runnerd/mac.json"
   ```

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $python = (Get-ScheduledTask -TaskName runnerd).Actions[0].Execute
       & $python C:\runnerd\runnerd.py build --force --config C:\runnerd\windows.json
   }
   ```

   On Windows, `run` brings back a multipassd that stopped answering, at start and while it serves (see What runnerd
   does on its own), but `build` doesn't. Hyper-V moves its Default Switch to a new subnet now and then, and
   multipassd then waits for the slots on the old one: every multipass command hangs, `multipass list` included.
   `build` then gives up on each slot once its command times out (120 s for `multipass list`, its first), logs the
   slot's failure with `is multipassd responding?` in it, and exits 1. When it fails that way, do what `run` does, in
   an elevated PowerShell: end multipassd, turn off the slots' VMs that aren't off (a build can have started some),
   and start the service again. A slot whose VM the build deleted is passed over. The block stops at the first
   command that fails:

   ```powershell
   & {
       $ErrorActionPreference = 'Stop'
       $config = Get-Content -Raw -LiteralPath C:\runnerd\windows.json | ConvertFrom-Json
       $slots = 1..$config.slots | ForEach-Object { "$($config.host)-$_" }
       Get-Process -Name multipassd -ErrorAction SilentlyContinue | Stop-Process -Force
       Get-VM -Name $slots -ErrorAction SilentlyContinue | Where-Object State -ne 'Off' | Stop-VM -TurnOff -Force
       Start-Service -Name Multipass
       & 'C:\Program Files\Multipass\bin\multipass.exe' list
       if ($LASTEXITCODE -ne 0) { throw "multipass list exited $LASTEXITCODE" }
   }
   ```

   If `multipass list` fails or hangs right after the start, multipassd may not be up yet (`run`'s recovery gives it
   up to 5 minutes): run `& 'C:\Program Files\Multipass\bin\multipass.exe' list` on its own again, not the block,
   which would end multipassd again.

   Once `multipass list` answers, run `build --force` again. The service starts again any slot it had as running when
   it ended, so multipass may report a slot Running or Unknown, not only Stopped. `build --force` deletes each slot
   that exists and launches it anew. A start of `run`, before a slot serves, leaves it as it is if it's Stopped, stops
   it if it's Running (forcing it off if it doesn't stop gracefully), and forces it off if it's Unknown; then it
   restores the slot's clean snapshot. With `reset: "relaunch"`, the start deletes and relaunches each slot instead.

5. Start runnerd, and check that every slot registers a runner and reports `Listening for Jobs`:

   ```bash
   /bin/launchctl bootstrap "gui/$(/usr/bin/id -u)" "$HOME/Library/LaunchAgents/com.infrahouse.runnerd.plist"
   /usr/bin/tail -f "$HOME/Library/Logs/runnerd.log"
   ```

   ```powershell
   & 'C:\Windows\System32\schtasks.exe' /Run /TN runnerd
   Get-Content -Encoding UTF8 -Wait -Tail 30 -LiteralPath C:\runnerd\runnerd.log
   ```

### Upgrading a Linux host

The same steps, as root. Fetch, see what would change, stop runnerd, and pull:

```bash
/usr/bin/git -C /root/runnerd fetch
/usr/bin/git -C /root/runnerd diff --stat HEAD origin/main
/usr/bin/systemctl stop runnerd.service
/usr/bin/git -C /root/runnerd pull --ff-only
```

`systemctl stop` drains runnerd, and returns once the busy runners' jobs have finished (see Operating). The host's
config is `/etc/runnerd/runnerd.json`, outside the clone, so the pull never touches it. Then, by what changed:

| Changed | Also |
| --- | --- |
| A file in `linux/` other than `runnerd-check-names` | Install it again, and load the rules (below). |
| `linux/runnerd-check-names` | Nothing: it runs from the clone. |
| `base.yaml` | Rebuild the slots (below). |
| `ec2.json` | Compare it with `/etc/runnerd/runnerd.json`, and take over what you need. |
| `apt_repositories`, `packages` or `prepull_images` in `/etc/runnerd/runnerd.json` | Rebuild the slots (below). |
| `slot.yaml`, on a host whose slots are made from the slot image | Rebuild the slots (below). |
| What goes into the slot image: `slot-image-id` prints another ID after the pull | Make the image again (below). |

A host whose config doesn't name `postgres:18` in `prepull_images` loses it at its next `build --force`, or, with
`reset: "relaunch"`, at the next launch once runnerd starts again: `base.yaml` used to pre-pull it, and doesn't any
more. `ec2.json` names no image. To move a host from `token_file` to the runner
App's token, install infrahouse-toolkit and set `token_command` as Setup: Linux's step 5 does, and check it, before
`token_file` goes.

To install the files in `linux/` again, run step 4's `install` commands, then these. `reenable` links the units as
their files now say, and starts or stops nothing. The loader replaces each table in one transaction, so the slots are
never without the rules:

```bash
/usr/bin/systemctl daemon-reload
/usr/bin/systemctl reenable runnerd-slot-rules.service runnerd.service
/usr/local/sbin/runnerd-slot-rules
```

To rebuild the slots:

```bash
/usr/bin/python3 /root/runnerd/runnerd.py build --force --config /etc/runnerd/runnerd.json
```

On a host whose slots are made from the slot image (see The slot image), print the image's ID with the config that
makes the image, before the pull and after it. A change to `base.yaml`, to the script that installs the contents or
to the way the image is made gives another ID, and the image the host has is no longer the one its runnerd asks for.
Make the image again with `slot-image`, then rebuild the slots from it, as above:

```bash
/usr/bin/python3 /root/runnerd/runnerd.py slot-image-id --config <the config that makes the image>
```

Start runnerd, and check that every slot registers a runner and reports `Listening for Jobs`:

```bash
/usr/bin/systemctl start runnerd.service
/usr/bin/journalctl --unit runnerd.service --follow
```

## Development

runnerd itself needs nothing outside Python's standard library. The tests and the linters (pytest, black, pylint)
go in a virtualenv:

```bash
python3 -m venv .venv
. .venv/bin/activate
make bootstrap
make lint
make test
```

The tests stand in for multipass, nft and GitHub: none of them starts a VM, loads a firewall rule or calls GitHub.
The ones in `tests/test_runner_script.py` run the slots' runner script, so they need a POSIX host (bash, `/bin/bash`
and `pgrep`): on Windows they're skipped, and so are the ones in `tests/test_linux_host.py` that run the Linux host's
loader and names check, with an nft, a bridge and a multipass that touch nothing, and those in
`tests/test_slot_contents_script.py`, which run the slots' contents script with stand-ins for `curl`, `gpg`,
`apt-get` and `docker`, and those in `tests/test_slot_clean_script.py`, which run the slot image's clean-up with
stand-ins for `cloud-init`, `timeout`, `sync` and `fstrim`, on a directory of their own. The tests of `slot-image`
stand in for `qemu-img` and for Multipass's directory of a slot's files too. One test asks a real `nft` to check
the rules files (`nft -c -f`, which loads nothing either): it runs only on Linux, as root, where `nft` is installed.
`make` alone lists the targets.

## Files

| File | What |
| --- | --- |
| `runnerd.py` | The host side, with its commands and the slots' scripts. Python 3.9+, standard library only. |
| `base.yaml` | cloud-init for a slot: what every pool's slots have. |
| `slot.yaml` | cloud-init for a slot made from the slot image: it installs nothing. |
| `mac.json`, `windows.json`, `ec2.json` | Example host settings, each pool's slot contents among them. |
| `com.infrahouse.runnerd.plist` | The Mac's LaunchAgent (a template). |
| `runnerd-task.xml` | The Windows scheduled task (a template). |
| `linux/slots.nft` | A Linux host's firewall rules for the slots: through the host, and to it. |
| `linux/slots-bridge-name.nft`, `linux/slots-bridge-ports.nft` | The rule between slots, and its fallback. |
| `linux/runnerd-slot-rules`, `linux/runnerd-slot-rules.service` | The rules' loader, and the unit that runs it. |
| `linux/runnerd-check-names` | Checks that Multipass names its bridge and ports as the rules expect. |
| `linux/runnerd.service` | A Linux host's systemd unit for `run`. |
| `tests/` | The tests (pytest). `tests/nft/` holds what `nft` printed with the rules loaded. |
| `Makefile`, `pyproject.toml`, `.pylintrc`, `requirements-dev.txt` | Development targets and the tools' settings. |

## License

Apache License 2.0; see `LICENSE`.
