# certs/: corporate root CA certificates (optional)

Use this folder only if ADO syncs, or other HTTPS calls, fail with:

```
CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain
```

That error means something on your network re-signs HTTPS traffic with its own root
CA. It could be a corporate proxy (Zscaler, Netskope, Palo Alto, FortiGate, Cisco
Umbrella), a VPN, or antivirus "HTTPS scanning" (Kaspersky, Avast/AVG, ESET,
Bitdefender). Windows trusts that root CA, but the container does not.

Every `.pem`, `.crt` or `.cer` file in this folder (PEM or DER) is **added** to the
public CA bundle. Certificate and hostname verification stay on. The folder is
mounted read-only and is never copied into the image. Its contents are git-ignored.

## 1. Find out which CA is intercepting

```bash
docker compose exec governance-agent python -m app.cli check-tls
```

Note the `issuer:` line, for example `CN=Zscaler Intermediate Root CA`. You can
also open `https://dev.azure.com` in a browser, click the padlock, then
Certificate, then Certification Path. The **top** entry is the root CA.

## 2. Export it from Windows (no admin rights needed)

* **GUI:** press Win+R and run `certmgr.msc`. Open Trusted Root Certification
  Authorities, then Certificates. Right-click the CA, choose All Tasks, then
  Export, then *Base-64 encoded X.509 (.CER)*, and save the file into this folder.
* **PowerShell**, run from the repo root. Replace `Zscaler` with your issuer name:

  ```powershell
  $ca = Get-ChildItem Cert:\CurrentUser\Root, Cert:\LocalMachine\Root |
        Where-Object Subject -like "*Zscaler*" | Select-Object -First 1
  Export-Certificate -Cert $ca -FilePath .\certs\corporate-root.cer
  ```

Export the **root** (the top of the certification path). If you are not sure
which one it is, export every certificate above `dev.azure.com`. Extra files do
no harm.

## 3. Restart and verify

```bash
docker compose up -d --force-recreate
```

```bash
docker compose exec governance-agent python -m app.cli check-tls
```

`check-tls` should now report `OK`, and `/health` shows `"tls": {"extra_ca_files": 1}`.
No rebuild is needed. If `pip` also fails during `docker compose build`, see the
`build_ca` note in `CLAUDE.md`.
