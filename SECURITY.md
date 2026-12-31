# Security

hubctl handles a router's admin password and can open ports to the internet, so I want to hear about holes in it.

## Reporting a problem

Please don't open a public issue for one. Use GitHub's private form: the Security tab of this repository, then "Report a vulnerability". The form is also at https://github.com/Peterhepden/bt-ee-hub-cli/security/advisories/new. Only I see what you send there.

It helps to say which version you have (`hubctl --version`), the hub's model and firmware (the first two lines of `hubctl status`), your operating system, and what you did.

Never attach a `hubctl dump`. Even with passwords left out it holds your public IP address, the hub's serial number, and every device's name and MAC address.

Only the latest version gets fixes.

## What counts

- anything that leaks the admin password, a Wi-Fi passphrase or a webhook address
- a way round the certificate check
- a change made on the hub without `--apply --plan`, apart from the temporary subscription that `hubctl ping` adds and removes
- a way round the port-forward checks (`deny_hosts`, the risky ports)
- text chosen by a device that reaches the terminal or a notification unescaped

## Known limits

hubctl can't fix these two, and [docs/security.md](docs/security.md) describes both:

- The hub's certificate and key look the same on every one of these hubs with the same firmware. See [The certificate](docs/security.md#the-certificate).
- The hub shows part of its settings to anyone on your network, without a password. See [What the hub shows without a password](docs/security.md#what-the-hub-shows-without-a-password).
