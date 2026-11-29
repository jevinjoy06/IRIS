# Voice dependencies (Python 3.13)

`voice/requirements.txt` lists what the voice pipeline needs. `voice/requirements.lock.txt` records the versions
that are known to work together on Python 3.13.0.

## How the lock was made

It is **not** a pip-compile output. It is a `pip freeze` of the working voice environment, filtered to the
direct requirements in `voice/requirements.txt` (no transitive packages, no hashes), written without network
access. `pyserial` and `pystray` were not installed in that environment, so they are listed as `# unpinned`.
The hub's `hub/requirements.lock.txt` is the hash-pinned pip-compile lock; regenerate the voice one the same way
when you have network access (`pip-compile --output-file=voice/requirements.lock.txt voice/requirements.txt`).

## Moonshine and torch on Python 3.13

`useful-moonshine==20241016` declares `torch==2.4.1`, which does not exist for Python 3.13, so it lives in its own
file and is installed without its declared dependencies. Run both:

    python -m pip install -r voice/requirements.txt
    python -m pip install --no-deps -r voice/requirements-moonshine.txt

## Checking your machine

`python scripts/setup.py` has a "Voice packages" step. It compares what is installed with the lock and, if
something is missing or a different version, prints which packages and the pip command that fixes it. It only
warns; text chat never needs these packages.

A test fails if the requirements files and the lock disagree.

## End-of-speech extension (VO-03)

When the first transcript of an utterance ends mid-clause (for example "set a timer for" or "turn on the lights
and"), the pipeline waits a little longer for the rest, then re-transcribes the joined audio. Keys in
`voice/config.json`: `eou_extend_enabled` (default true), `eou_extend_ms` (extra wait, default 900),
`eou_extend_cap_ms` (ceiling on the total trailing silence, default 2000, never above 3000) and
`eou_extra_words` (more trailing words that count as unfinished; `eou_words` replaces the built-in list). It never
waits when the silence cutoff already reached the cap. The logic is in `voice/endpoint.py`.
