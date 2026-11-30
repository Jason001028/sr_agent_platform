"""Read the latest SR job's executor, pipeline and publication timings."""

import argparse
import json
import sys
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.services.sr_timing import audit, job_logs


QUEUE_URL = 'http://127.0.0.1:8000/api/queue'


def queue_task(url, job_id):
    with urlopen(url, timeout=10) as response:
        tasks = [t for t in json.load(response)['tasks'] if t.get('job_id') is not None]
    if job_id is not None:
        task = next((t for t in tasks if str(t['job_id']) == job_id), None)
        if task is None:
            raise ValueError('Job {} is absent from the local queue'.format(job_id))
        return task
    if not tasks:
        raise ValueError('No submitted SR jobs in the local queue')
    # Retry reuses the queue row and its created_at. The generated batch script
    # is rewritten for each submission, including a retry of an old row.
    def attempt_time(task):
        try:
            return Path(task['batch_script']).stat().st_mtime
        except (OSError, TypeError, KeyError):
            return task.get('started_at') or task.get('created_at') or 0
    return max(tasks, key=attempt_time)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job-id', help='inspect a specific job instead of the most recent attempt')
    parser.add_argument('--queue-url', default=QUEUE_URL)
    parser.add_argument('--log', action='append', type=Path, help='direct log input when the local queue is unavailable')
    args = parser.parse_args()
    if args.log:
        task, paths = {'job_id': args.job_id}, args.log
    else:
        task = queue_task(args.queue_url, args.job_id)
        paths = job_logs(task)
    print(json.dumps(audit(task, paths), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print('SR timing audit failed: ' + str(exc), file=sys.stderr)
        sys.exit(1)
