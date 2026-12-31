Throwaway self-signed certificates and keys used only by the tests.
They protect nothing; regenerate with:

    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 36500 -subj "/CN=bthomehub.home" -keyout hub.key -out hub.pem

Four more for tests/test_tls.py, just as throwaway: every key here was made for these tests
and protects nothing.

- `expired.pem`, `expired.key`: self-signed and long out of date (valid for one day,
  1 January 2020). A pinned certificate must go on working after it expires.
- `ca.pem`: a made-up certificate authority, "hubctl test CA". Its key was deleted as soon as
  it had signed the two below.
- `leaf.pem`, `leaf.key`: a certificate issued by that authority, the way a real hub's is
  issued by BT's. It must work as the pin without the authority's own certificate.
- `leaf2.pem`, `leaf2.key`: a second one from the same authority, with the same name
  (`hub.test`) and another key. A pin on `leaf.pem` must refuse it.

Made with OpenSSL 4.1.0 (`-not_before` and `-not_after` need 3.4 or later):

    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -not_before 20200101000000Z -not_after 20200102000000Z -subj "/CN=hub.test" -keyout expired.key -out expired.pem
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -not_before 20260101000000Z -not_after 21260101000000Z -subj "/CN=hubctl test CA" -keyout ca.key -out ca.pem
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj "/CN=hub.test" -keyout leaf.key -out leaf.csr
    openssl x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -CAcreateserial -not_before 20260101000000Z -not_after 21260101000000Z -out leaf.pem
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj "/CN=hub.test" -keyout leaf2.key -out leaf2.csr
    openssl x509 -req -in leaf2.csr -CA ca.pem -CAkey ca.key -CAcreateserial -not_before 20260101000000Z -not_after 21260101000000Z -out leaf2.pem
    rm ca.key ca.srl leaf.csr leaf2.csr

In Git Bash on Windows, run `export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'` first, or the
shell turns `/CN=...` into a file path.
