# Examples

| Folder | What it shows |
| --- | --- |
| [`lua-scripts/`](lua-scripts/) | Lua functions and triggers for real cases: validation, audit, secondary index, bank transfers, rate limits, sessions, locks, and an API built from them with `zest.call` |
| [`app/`](app/) | A FastAPI web app on ZestDB (a link shortener), with its Docker Compose file |
| [`monitoring/`](monitoring/) | ZestDB scraped by Prometheus, with a ready-made Grafana dashboard |
| [`replication/`](replication/) | One primary and two replicas |
| [`full/`](full/) | All of it together: a shop that uses almost every command, an admin panel that watches and queries the replicas, Prometheus and Grafana |

Each Compose example runs the image published on Docker Hub, `benahmedadam/zestdb`. With `--build`, it builds the server from this repository instead (`build: ../..`), to run the code you have checked out, and tags it with the same name. Run it from its folder:

```bash
docker compose up                # pulls the image; Ctrl+C stops it
docker compose up --build        # builds the image from this repository
docker compose down -v           # removes the containers and their data
```

`docker compose attach <service>` opens the server's REPL, where commands run as admin (`Ctrl+P` `Ctrl+Q` detaches). The accounts are for local tests only: replace them before publishing a port.

## app

A link shortener: `link:<code>` holds the URL, `clicks:<code>` counts the redirects (`incr`). A link can have a TTL, and both keys then expire together (`setnx`, `expire`, `setex`).

- http://localhost:8000: the web page.
- http://localhost:8000/docs: the JSON API (`POST /api/links`, `GET /api/links/{code}`, `DELETE ...`, `GET /api/stats` for `info`).
- It talks to ZestDB through the official Python client, [zestdb-py](https://github.com/ZestDB-HQ/zestdb-py): one connection, typed commands and pipelines.

To run the app without Docker, against a server on `127.0.0.1:7321` with the user of [`app/zestdb.yaml`](app/zestdb.yaml) (Python 3.11+):

```bash
cd app
pip install -r requirements.txt
uvicorn main:app --reload        # ZEST_HOST, ZEST_PORT, ZEST_USER and ZEST_PASSWORD override the defaults
```

## monitoring

- Grafana: http://localhost:3000, with the ZestDB dashboard as its home page. It shows keys, connections, cache hit ratio, requests and p99 latency by operation, disk use, rate limits and compactions.
- Prometheus: http://localhost:9090. It scrapes `zestdb:1237/metrics` every 5 seconds.

To put some load on it, from the repository root (user `demo`/`demo`):

```bash
pip install -r benchmark/requirements.txt
```
```bash
python benchmark/bench_kv.py --user demo --password demo --entries 100000 --batches 1000
```

The metrics are described in [operations](../docs/operations.md#prometheus-metrics).

## replication

| Service | DBPort | WebPort |
| --- | --- | --- |
| `primary` | 7321 | 1237 |
| `replica1` | 7322 | 1238 |
| `replica2` | 7323 | 1239 |

The replicas log in as `repl` (role `replica`) and get a full sync on their first link. Then try:

```bash
docker compose attach primary    # s hello "world", then Ctrl+P Ctrl+Q
docker compose attach replica1   # g hello gives "world"; s x "y" is refused with code 312
docker compose restart primary   # new history: each replica gets a full sync again
docker compose stop replica2     # write on the primary, then start it again: it resumes the stream
```

`info` shows the replication state on each side, and `/metrics` shows `zestdb_replication_next_seq` (http://localhost:1237/metrics against http://localhost:1238/metrics). The replicas connect without TLS here. See [replication](../docs/configuration.md#replication) for `useSSL` and `primaryCA`.

## full

A coffee gear shop on one primary and two replicas, with Prometheus and Grafana.

| Service | Address |
| --- | --- |
| `shop` | http://localhost:8000 (shop admin account: `admin` / `admin`) |
| `primary` | DBPort 7321, WebPort 1237 |
| `replica1`, `replica2` | DBPorts 7322 and 7323, WebPorts 1238 and 1239 |
| `grafana` | http://localhost:3000, home dashboard: the cluster |
| `prometheus` | http://localhost:9090 |

The shop writes to the primary as `shop` (role `write`) and reads its catalog from a replica as `reader` (role `read`), in turn. It uses [zestdb-py](https://github.com/ZestDB-HQ/zestdb-py), and [`zest.py`](full/app/zest.py) records each of its calls: each page ends with the list of calls it made, with the node, the code and the time of each.

- **Shop:** accounts (`setnx`), sessions renewed on every page (`expire`), a cart of counters (`incr`, `decr`, `persist`, `delby`), sales that expire (`setex`, `ttl`). Orders go through [`shop.lua`](full/app/shop.lua): `call checkout` takes the stock of every line or of none, and its triggers check prices and sales, delete a product's keys with it, and audit each order.
- **Admin panel** (`/admin`):
  - Replication: the state of each node, refreshed every second (role, link, `nextSeq`, lag). A test writes 1, 1000 or 10000 keys on the primary (or 1 key 20 times), then shows how long each replica took to catch up.
  - A console that sends any command to any node, as admin. A write on a replica gives code `312`.
  - A key browser by node and prefix (`keys`, `count`), with values and TTLs.
  - Products (`setnx`, `cas` on the price, `setexat`, `expireat`), orders (`setby`, `delby`), the database (`save`, `lsaves`, `restore`, `flush`, `reload`, `readOnly` through `scfg`), users (`user add`, `passwd`, `role`, `del`) and the script (`script load`, `unload`).

The accounts of the servers are in [`full/config/`](full/config/): `shop`, `reader`, `admin` and `repl`, with the passwords `<name>-secret`.
