# Security model

hubctl holds the admin password of your router, an EE Smart Hub Plus or BT Smart Hub 3, and can open ports to the internet. This page says what it does to keep that safe, and where the limits are.

## What it connects to

hubctl connects to the hub, and to a webhook address if you give `watch` or `notify-test` one. A webhook is a web address that takes messages for a service such as ntfy, Discord or Slack. hubctl connects to nothing else. There is no telemetry and no update check.

The connection to the hub doesn't go through the proxy your system is set to use for the web. There is an exception: the MQTT library that carries the connection would use a proxy named in an `mqtt_proxy` environment variable, but only if the PySocks package is installed next to hubctl, and hubctl doesn't install it.

A message to an `https://` webhook goes through your system's proxy, if there is one. A plain `http://` one, which is only allowed to an address on your own network, never does.

`--toast` shows a notification by running a program that is already on your computer: Windows PowerShell, `osascript` on macOS or `notify-send` on Linux.

## The admin password

- It is kept in the operating system's password store: Windows Credential Manager, macOS Keychain, or Secret Service on Linux. The entry is service `hubctl`, account `admin@<hub address>`.
- It is never written to a file or a log, and there is no option or environment variable for it. `hubctl login` asks for it without showing it, and stores it only after the hub has accepted it.
- When standard input is not a terminal, `login` reads the password from it as one line, for a script that already holds it. Nothing hides it there, and the prompt says so.
- On a computer with no password store, `login` stops before it asks, so the password is never sent to the hub and then lost. A Linux machine without a desktop session usually has none. `status`, `get`, `ls` and `instances` still work there, and show what the hub gives without a password.
- It is sent only to the hub, over an encrypted connection (TLS), to a hub that shows the certificate you saved.
- Once it is stored, hubctl sends it on every command that connects to the hub, `status` and `get` included. `--open` leaves it out.
- hubctl never retries a refused password by itself. Hub Manager, the hub's own web page, keeps count of failed logins, and repeated wrong passwords can lock you out of it. I haven't tested how many it takes, or for how long.
- `hubctl watch` reconnects when the connection drops, and each reconnect sends the password again. It waits longer each time and gives up after `--max-failures` attempts. A refused password stops it at once.

## The certificate

The hub proves which device it is with a certificate. That certificate is issued by BT's own private authority and names `bthomehub.home`, so the usual check can't pass. Most tools switch the check off. hubctl saves the certificate once and accepts only that one from then on. This is called pinning.

- `hubctl trust` or `hubctl login` shows the certificate's SHA-256 fingerprint, the long number that identifies it, and asks before saving it. `hubctl trust --yes` saves it without asking, for scripts. No other command saves one.
- Until one is saved, no other command connects to the hub: it stops with exit code 2. A command that needs the admin login looks for the stored password first, and stops with exit code 4 if there is none.
- If the hub later shows a different certificate, hubctl stops (exit code 2) and `hubctl trust` shows both fingerprints. After a firmware update or a new hub, `hubctl trust --replace` saves the new one.
- The saved certificate is the only thing trusted: the system's certificate authorities play no part.
- The saved file must hold exactly one certificate. A file with two, or a damaged one, is refused (exit code 2) until `hubctl trust --replace` writes a fresh one.
- The certificate's dates aren't checked, for two reasons: the certificate you saved is the identity, and the hub's certificate runs out long before most hubs are replaced.

Exit code 2 is also what a mistyped command line gives, such as an unknown option. The message says which it was.

### The limit

The certificate looks the same on every one of these hubs with the same firmware (its issuer is "BT Hub Intermediate CA-firmware"), which means the matching key is in every one of those hubs too. "The same on every hub" is what the certificate's issuer name suggests. I haven't compared two hubs.

So the check proves you are talking to a hub of this kind on that firmware. It can't prove the hub is yours.

Anything that holds that key would pass the check: another hub of this kind placed on your network, or a program using the key taken out of one. It would then be sent your admin password, because hubctl sends the password on every command unless you pass `--open`. Hub Manager has the same weakness. Nothing in hubctl can change this.

The check still stops the ordinary case: some other device or program on your network answering in the hub's place.

## What the hub shows without a password

The hub has a second login that is no secret: its user name and password are both `default`, and they are in Hub Manager's code for anyone to read. hubctl calls it the open level. `status`, `get`, `ls` and `instances` use it when no password is stored or when you pass `--open`.

It shows more than the model and firmware. Anyone on your home network can read these without a password:

- the model and the firmware version
- every Wi-Fi network's name (SSID), whether it is on, its security mode and whether WPS is on
- the radios, their bands and channels
- the hub's own interface names and addresses, including your public IPv4 and IPv6 addresses
- the DHCP pools' router, DNS servers and lease time
- the Ethernet ports' speeds and byte counters
- the state of the LEDs
- the status of the phone line (Digital Voice)
- the list of USP subscriptions
- the names of the hub's software modules

It doesn't show the connected devices, the port forwards, the firewall, the event log, any password, or how long the hub has been up. Nothing can be changed at this level.

This is how the hub behaves, whatever program asks, and hubctl can't change it. It is worth knowing if other people use your network. I haven't tested whether the guest Wi-Fi can reach it. `hubctl --open get Device.` prints what your own hub shows.

## Changes

- Every command that changes a setting is a dry run. It prints a plan and a plan ID and changes nothing.
- The ID is an 8-character hash of the changes, of what they apply to and of the values they replace.
- To apply, you repeat the command with `--apply --plan ID`. hubctl works the plan out again. If it isn't the one you saw, because the hub changed in between or the command is different, it refuses. `--apply` without `--plan` is refused too. So you can't apply something you haven't seen.
- The ID is not a password and it won't stop a determined attacker: it is short (32 bits), and a plan that doesn't depend on the hub's state, such as a restart, has the same ID every time.
- Before applying, hubctl saves a snapshot of every setting the hub has (its whole data model), with passwords left out, and says where it is. It keeps the newest 50 of these.
- Right before each write it checks that the hub still has what the plan expected. Row numbers get reused, and without this a delete could hit a different rule.
- After applying, it reads every change back, for up to 10 seconds, because the hub is slow to show some changes. It then says "Done and verified". For something the hub has nothing to show for, such as a restart, it says "Done".
- If one step of several is refused, or you press Ctrl+C part-way, the steps before it are undone, and the error says what was undone and what wasn't.
- `hubctl set` only accepts everyday switches on its own: Wi-Fi, radio, UPnP, forward and reservation on/off, network name, channel, LEDs. Anything else, such as DNS, the firewall, passwords or remote management, needs `--allow-sensitive`.

What this doesn't cover:

- A restart can't be undone. A deleted rule that a device made over UPnP isn't put back either, because the device makes it again itself.
- If the hub accepts a change and then doesn't show it, hubctl says so and leaves things as they are.
- If no answer comes back at all (a timeout, a dropped connection), the hub may or may not have made the change. hubctl says so. Look before you try again.
- Ctrl+C while hubctl is reading the changes back undoes nothing. The changes are made by then, and the message lists them.
- The snapshot is for looking things up and for `hubctl restore`, which puts back port forwards, reservations, UPnP and the Wi-Fi switches. It is not a full restore of the hub.
- `restore` trusts the snapshot to be right. If the hub was showing a table as empty at the moment the snapshot was taken, which it does now and then, the plan removes every row of that table. The plan lists each removal, so read it before you apply it.

Every Smart Hub answers at the same address, so a snapshot also records the hub's serial number. `restore` refuses a snapshot of another hub unless you add `--other-hub`.

## Port forwards

Every command that can make a forward live goes through the same checks: `portmap add`, `portmap edit`, `portmap enable`, `restore` and `set`.

- The target must be an ordinary IPv4 address on the hub's own network. An address outside that network is refused. So are the network and broadcast addresses, and every address of the hub itself, which would put its admin pages on the internet.
- If the hub doesn't give its own address and subnet mask at that moment, the forward is refused, because the target can't be checked.
- An address in the policy's `deny_hosts` is refused, with no override.
- A forward that exposes a risky service is refused unless you add `--allow-risky` or list the port in the policy's `allow_ports`. The list covers remote administration, file sharing, databases and cameras, and is in [audit.md](audit.md#the-two-lists-the-commands-obey). Both the outside port and the device's port are checked, for every port of a range.
- A rule's name can't contain `|`, control characters or invisible ones. Such a name would read as a different one in Hub Manager or in a listing.
- `restore` checks the target of a forward it adds again even when that forward was switched off in the snapshot. A snapshot file that someone edited can't bring in a rule that points at the hub or outside your network.

## One read command writes

`hubctl ping` adds a temporary notification subscription to the hub, which is how the hub reports the result, and removes it when the ping ends. It does this without a plan. If the row can't be removed, because the hub has stopped answering for instance, hubctl warns that it may be left on the hub. The row is marked as not persistent, so it should go when the hub restarts.

Nothing else outside the plan-and-apply flow writes to the hub.

## Secrets on screen and in files

The hub returns Wi-Fi passphrases in clear text to anyone with the admin login. hubctl hides them:

- `get`, `ls`, `instances`, `dump`, `diff` and the change plans show `<redacted>` in place of any value whose parameter name looks like a password, passphrase, passcode, pre-shared key, private key, WEP key, secret, token, credential or user name, or ends in `Key`, `PIN`, `PINCode` or `Cookie`.
- A name that only says something about a secret is shown: one that ends in `Required`, `Enable`, `Enabled`, `Supported`, `Selectable`, `Interval`, `Length` or `Status`, such as `PasswordRequired`.
- `get --show-secrets`, `diff --show-secrets` and `dump --include-secrets` show them when you ask. Change plans always hide them.
- `hubctl wifi` never reads the passwords at all.
- `hubctl set PATH -` asks for the new value, so a password stays out of your command history.

Two limits:

- Redaction goes by the parameter's name. A secret stored under a name hubctl doesn't recognise would not be hidden. I found no secret that was left showing, but I haven't checked every firmware.
- A redacted dump is not anonymous. It still holds your public IP address, the hub's serial number, your network names, and every device's name and MAC address. Don't post one in an issue.

Snapshots and the two lists of devices (`known-devices.json`, `seen-devices.json`) are written so that only your user can read them (mode 600 on Linux and macOS; on Windows the folder's permissions apply).

## Names chosen by devices

Device names, log lines and rule descriptions come from whatever is on your network. Before hubctl prints one or sends it in a notification, it replaces three kinds of character with a space: control characters (which could move the cursor or recolour the terminal), zero-width characters and the marks that reverse reading direction. It also escapes its own colour markup. One event is always one line.

## Notifications

- hubctl never prints a webhook address in full, even when a notification fails, because the address usually holds a secret token. It names the webhook by its host alone, as in `webhook 127.0.0.1`. `HUBCTL_WEBHOOK` keeps the address off the command line.
- Webhooks must be `https://`, except to an address on your own network. Redirects are refused. [watch.md](watch.md#webhooks) says which addresses count as your own network.
- A notification that fails is sent again later. One that the server refuses outright is given up after three tries, and `watch` says so.
- Discord messages can't ping anyone or show link previews. Discord and Slack formatting in device names is escaped.
- What is sent leaves your network: device names, LAN addresses, MAC addresses, and your public IP address in a `wan-ip` message. It goes to whichever service the webhook belongs to.

## Reporting a problem

See [SECURITY.md](../SECURITY.md).
