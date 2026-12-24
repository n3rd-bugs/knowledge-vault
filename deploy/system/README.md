# System-level units (root, `/etc/systemd/system`)

`scripts/install_systemd.sh` installs every file in `systemd/` as a **user** unit. The
files here are the owner box's **system** units and drop-ins, which that script never
touches. They are checked in so the box can be rebuilt; install them by hand:

```bash
sudo install -m644 deploy/system/kb-rerank.service /etc/systemd/system/
sudo install -D -m644 deploy/system/kb-rerank.service.d/cache-ram.conf \
     /etc/systemd/system/kb-rerank.service.d/cache-ram.conf
sudo install -D -m644 deploy/system/ollama.service.d/override.conf \
     /etc/systemd/system/ollama.service.d/override.conf
sudo systemctl daemon-reload && sudo systemctl restart ollama kb-rerank
```

| File | Why |
|---|---|
| `ollama.service.d/override.conf` | one model slot (`OLLAMA_MAX_LOADED_MODELS=1`) and `OLLAMA_NUM_PARALLEL=1` — see the comments in the file |
| `kb-rerank.service` | Qwen3-Reranker sidecar on `172.17.0.1:8324`, run from a **pinned** llama-server runtime under `/opt/kb-rerank/` |
| `kb-rerank.service.d/cache-ram.conf` | host-RAM prompt cache off (RSS 9.4 GB → 1.8 GB) |

## The reranker runtime is pinned, not Ollama's

`kb-rerank` used to run `/usr/local/lib/ollama/llama-server`. Ollama's installer replaces
that directory wholesale, so an Ollama upgrade silently swapped the reranker's llama.cpp
build — or stranded `GGML_BACKEND_PATH`, which falls back to the CPU without an error
(15 s vs 0.4 s per call, then the fail-open rerank leg hides it). The runtime is now a
copy (`cp -a`) of the directory that shipped with Ollama 0.31.1 at
`/opt/kb-rerank/llama-0.31.1/`; the binaries have `RUNPATH=$ORIGIN`, so every library
resolves inside it. Check with:

```bash
sudo grep -oE '/[^ ]+\.so[^ ]*' /proc/$(systemctl show -p MainPID --value kb-rerank)/maps | sort -u
```

Changing that runtime is its own measured change: capture scores for a fixed request
before and after, and compare from the **second** call on — the first call after a
restart differs by up to ~0.1 (warm-up), later calls are bit-identical.

## The reranker on a new machine

No backup holds its model or its program. Both are public. The checksums say whether they are the files
that this server used:

| File | From | SHA-256 |
|---|---|---|
| `Qwen3-Reranker-0.6B.Q8_0.gguf`, 639,153,344 bytes | [huggingface.co/Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp](https://huggingface.co/Voodisss/Qwen3-Reranker-0.6B-GGUF-llama_cpp) | `6ddab39a36c6c87fdb76f0e5f05657012d5dbc97034c0983c157f17ef9f34d55` |
| `ollama-linux-amd64.tar.zst` | [Ollama 0.31.1](https://github.com/ollama/ollama/releases/tag/v0.31.1) | `d297381efc136451f6fabb9dd644a67f70fe51c16815a0c4a95ff0e327a3afb4` |

Take exactly this model file. Others have the same name, and one that does not fit answers too, with the
same score for everything. Put both files into an empty folder and run there:

```bash
sha256sum Qwen3-Reranker-0.6B.Q8_0.gguf ollama-linux-amd64.tar.zst     # as in the table
mkdir -p ~/kb/models && mv Qwen3-Reranker-0.6B.Q8_0.gguf ~/kb/models/qwen3-reranker-0.6b-q8_0.gguf
sudo mkdir -p /opt/kb-rerank unpacked
sudo tar --zstd --no-same-owner -xf ollama-linux-amd64.tar.zst -C unpacked
sudo mv unpacked/lib/ollama /opt/kb-rerank/llama-0.31.1
```

Write your user and your path to the model into `kb-rerank.service`, then install the units as above. In the
repository this must print `'ok': True`:

```bash
uv run python -c 'from kbcore import rerank; print(rerank.probe())'
```

## Upgrading Ollama (manual tarball; never `install.sh`)

`install.sh` rewrites `/etc/systemd/system/ollama.service` (with whatever `PATH` the
calling shell had) and restarts the service mid-whatever-is-running. Do it by hand,
with the GPU idle and no `kb-consolidate` run active:

```bash
V=0.40.11; D=/var/tmp/ollama-$V
mkdir -p $D && cd $D
curl -fsSLO https://github.com/ollama/ollama/releases/download/v$V/sha256sum.txt
curl -fsSLO https://github.com/ollama/ollama/releases/download/v$V/ollama-linux-amd64.tar.zst
grep 'ollama-linux-amd64.tar.zst$' sha256sum.txt | sha256sum -c -
OLD=$(ollama -v | awk '{print $NF}')
sudo systemctl stop ollama
sudo mkdir -p /opt/ollama-rollback/$OLD
sudo mv /usr/local/bin/ollama /opt/ollama-rollback/$OLD/ollama
sudo mv /usr/local/lib/ollama /opt/ollama-rollback/$OLD/lib-ollama
sudo tar --zstd --no-same-owner -xf ollama-linux-amd64.tar.zst -C /usr/local
sudo systemctl start ollama
```

Rollback = stop the service, move the two paths back from `/opt/ollama-rollback/$OLD/`,
start it. Models live in `/usr/share/ollama/.ollama/models` and are not touched by
either direction.

After an upgrade, before the next nightly: every production model must load **100 %
GPU** at `num_ctx` 16384 (`ollama ps`, and the `projected to use` line in
`journalctl -u ollama`), and the extraction / judge / embedding parity benches must be
run against the previous version's numbers.
