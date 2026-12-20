# One file's conversion, and a run over the upload directory with its state and metrics.

import hashlib
import shutil
from collections import Counter

from .brc import parse_brc
from .util import FormatError, log, series
from .vm import import_lines
from .wican import batch_source, batch_stem, file_order, is_batch, parse_jsonl, split_trips

RESULTS = ("ok", "failed", "too_old")


def read(path, data, cfg):
  """FILE's samples as (name, unit, value, ms), its source (the dongle, adapter or car it
  came from, the key of cfg.car_sources) and how many rows it dropped; raises FormatError."""
  if not is_batch(path):
    samples, source = parse_brc(data, cfg.timezone)
    return samples, source, 0
  samples, dropped = parse_jsonl(data)
  source = batch_source(batch_stem(path))
  if source is None:
    raise FormatError("not named <source>-<cursor>-<hash>, so its car is unknown")
  return samples, source, dropped


def labelled(path, samples, car, trips, cfg):
  """FILE's samples as (series, value, ms) for CAR. trips is {car: (ms, trip)}, the last
  trip per car, updated in place for batches; a recording's trip is its file stem."""
  if not is_batch(path):
    return [(series(n, u, path.stem, car), v, ms) for n, u, v, ms in samples]
  rows, trips[car] = split_trips(samples, trips.get(car), cfg.timezone)
  return [(series(n, u, trip, car), v, ms) for n, u, v, ms, trip in rows]


def ingest(cfg, post, now):
  """Imports every settled file in cfg.car_dir not yet in the state file. post(body)
  raises on failure, which stops the run before the file is recorded, so the next run
  retries it."""
  car_dir, state = cfg.car_dir, cfg.state_dir / "state"
  oldest_ms = (now - cfg.retention_days * 86400) * 1000
  (car_dir / "failed").mkdir(parents=True, exist_ok=True)
  cfg.state_dir.mkdir(parents=True, exist_ok=True)
  state.touch()
  seen = {line.split("\t")[0] for line in state.read_text().splitlines()}
  # TSV: car, the last imported row's ms, its trip
  trips_file = cfg.state_dir / "trips"
  trips = {}
  if trips_file.exists():
    for line in trips_file.read_text().splitlines():
      name, ms, trip = line.split("\t")
      trips[name] = (int(ms), trip)

  def record(sha, result, samples, name):
    with state.open("a") as f:
      f.write(f"{sha}\t{result}\t{samples}\t{int(now)}\t{name}\n")
    seen.add(sha)
    log(f"{name}: {result} ({samples} samples)")

  def save_trips():
    tmp = trips_file.with_suffix(".tmp")
    tmp.write_text("".join(f"{name}\t{ms}\t{trip}\n" for name, (ms, trip) in sorted(trips.items())))
    tmp.replace(trips_file)

  waiting = Counter()
  # Each car's batches in cursor order, so its trips continue across them
  for path in sorted(car_dir.iterdir(), key=file_order):
    # Files modified in the last minute may still be uploading.
    if not path.is_file() or path.stat().st_mtime > now - 60:
      continue
    if path.suffix.lower() != ".brc" and not is_batch(path):
      continue
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if sha in seen:
      continue
    # Trips change only once the file is imported.
    pending = dict(trips)
    try:
      samples, source, dropped = read(path, data, cfg)
      car = cfg.car_sources.get(source)
      # Labelled even while its car is unknown, so a file that can't convert fails now
      lines = labelled(path, samples, car or source, pending, cfg)
    # Not just FormatError: out-of-range numbers raise OverflowError, ValueError or OSError
    # deep in the conversion, and a file left in place would stop every later run.
    except Exception as e:
      log(f"{path.name}: {e}", err=True)
      shutil.move(path, car_dir / "failed" / path.name)
      record(sha, "failed", 0, path.name)
      continue
    if dropped:
      log(f"{path.name}: dropped {dropped} rows with an unknown time")
    # VictoriaMetrics silently drops samples outside its retention.
    if min(ms for _, _, ms in lines) < oldest_ms:
      record(sha, "too_old", len(lines), path.name)
      continue
    if car is None:
      # Left in place and unrecorded, so the first run after its source is mapped imports it
      waiting[source] += 1
      continue
    post(import_lines(lines).encode())
    if pending != trips:
      trips = pending
      save_trips()
    record(sha, "ok", len(lines), path.name)

  for source, n in sorted(waiting.items()):
    log(f"{n} files wait for {source} in the car sources", err=True)

  counts = Counter(line.split("\t")[1] for line in state.read_text().splitlines())
  lines = [
    "# HELP car_ingest_files_total Car recordings and logger batches processed, by outcome.",
    "# TYPE car_ingest_files_total counter",
  ]
  lines += ['car_ingest_files_total{result="%s"} %d' % (r, counts[r]) for r in RESULTS]
  lines += [
    "# HELP car_ingest_last_success_timestamp_seconds Unix time of the last car_ingest run that completed.",
    "# TYPE car_ingest_last_success_timestamp_seconds gauge",
    f"car_ingest_last_success_timestamp_seconds {int(now)}",
    "# HELP car_ingest_files_waiting Files left in place because their source isn't in the car sources.",
    "# TYPE car_ingest_files_waiting gauge",
    f"car_ingest_files_waiting {waiting.total()}",
  ]
  # node_exporter's textfile collector only reads *.prom, so the rename is atomic for it.
  metrics = cfg.metrics_file
  metrics.parent.mkdir(parents=True, exist_ok=True)
  tmp = metrics.with_suffix(".tmp")
  tmp.write_text("\n".join(lines) + "\n")
  tmp.chmod(0o644)
  tmp.replace(metrics)
