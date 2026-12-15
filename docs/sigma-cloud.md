# Experimental Sigma Cloud probe

This standalone read-only experiment is based on the S-Mobile Cloud 1.7.2 application bundle. It is not a Home Assistant transport yet. Use only your own authorized account. No live server validation has been performed.

## Run

```sh
python3 -m venv .venv-cloud
source .venv-cloud/bin/activate
python -m pip install -r scripts/requirements-cloud.txt
python scripts/test_sigma_cloud.py --duration 120
```

Enter your cloud account email and password interactively. Do not enter the keypad PIN instead of the cloud password. TLS verification remains enabled. The script does one login, reads user/userInfo, then connects with a token query parameter. No automatic reconnect or command submission. Keep the environment separate from Home Assistant because the app uses Engine.IO 3 / Socket.IO protocol 4 (legacy Python client generation).

The snapshot and change messages print numeric protocol codes without interpreting them. Panel serials, names, credentials and tokens are omitted. Test with your system disarmed by opening and closing a known door. A successful login alone does not establish that the socket or push events work. If the connection fails, share only the redacted stage/error output. Stop with Ctrl+C. Do not enable HTTP or socket debug logging because URLs can contain tokens.

The server is external and undocumented for this use; compatibility, account session interactions, and event delivery must be validated before any integration work. The probe does not alter the local TCP integration or its dependencies.
