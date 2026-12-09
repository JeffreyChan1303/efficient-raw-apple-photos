# Beta waitlist

From the repository root, run:

```sh
python3 web/server.py
```

Open [the local waitlist](http://127.0.0.1:8765). The server listens only on the
loopback interface. It stores submitted signup emails and UTC timestamps in
`web/state/waitlist.sqlite`. Duplicate addresses share one entry. Use
`--database` to choose another private location or `--port` to choose a different port.

Use a sample address such as `beta@example.com` for a local trial. For the
HTTP integration tests, run:

```sh
python3 -m unittest discover -s web -v
```

The beta page describes the proposed Mac workflow. Public hosting, sending
emails, billing, Photos access, and media uploads are outside this prototype.
