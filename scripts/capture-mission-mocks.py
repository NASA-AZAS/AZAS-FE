#!/usr/bin/env python3
"""Capture AZAS app API responses using the app's default mission request (stdlib only)."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import quote, urlencode, urlsplit


def utc():
    return datetime.now(timezone.utc).isoformat()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    compact = isinstance(value, dict) and isinstance(value.get('data'), dict) and 'samples' in value['data']
    data = (json.dumps(value, ensure_ascii=False, indent=None if compact else 2,
                       separators=(',', ':') if compact else None) + '\n').encode()
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_bytes(data)
    temporary.replace(path)
    return hashlib.sha256(data).hexdigest()


def safe(value):
    return re.sub(r'[^a-zA-Z0-9_.-]', '_', str(value))


class Capture:
    def __init__(self, base, root, workers):
        self.base = base.rstrip('/')
        self.url = urlsplit(self.base)
        if self.url.scheme != 'https':
            raise ValueError('Use an HTTPS API base URL')
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.local = threading.local()
        self.workers = workers
        manifest = root / 'manifest.json'
        self.meta = json.loads(manifest.read_text()) if manifest.exists() else {
            'schemaVersion': 1, 'startedAt': utc(),
            'scope': {'requestBody': {'missionDeadlineUtc': '2029-12-31'},
                      'surfaceDurationHours': 48, 'observerHeightMeters': 1,
                      'arrivalSelection': 'all SATISFIED arrivalWindows[].startUtc exposed by the app',
                      'launchCandidates': 'all candidates returned for default and selected arrivals',
                      'surfaceCandidates': 'all opportunity candidates and selected-arrival candidates',
                      'historicalTrajectories': 'up to 100 existing records per run (API limit)',
                      'arbitraryMissionInputsIncluded': False},
            'sites': {}, 'requests': {}, 'issues': {}, 'complete': False,
        }
        self.count = 0

    def flush(self):
        with self.lock:
            self.meta['updatedAt'] = utc()
            save(self.root / 'manifest.json', self.meta)

    def key(self, method, path, body):
        return method + ' ' + path + ((' ' + json.dumps(body, sort_keys=True, separators=(',', ':'))) if body is not None else '')

    def issue(self, key, message):
        with self.lock:
            self.meta['issues'][key] = {'message': str(message), 'at': utc()}
            self.flush()
        print('ISSUE', key, str(message)[:200], flush=True)

    def record(self, key, method, path, body, file, payload, status, fetched, captured_at=None):
        with self.lock:
            digest = save(self.root / file, payload) if fetched else hashlib.sha256((self.root / file).read_bytes()).hexdigest()
            self.meta['requests'][key] = {
                'method': method, 'path': path, 'body': body, 'file': file,
                'httpStatus': status, 'capturedAt': captured_at or utc(), 'sha256': digest,
            }
            self.meta['issues'].pop(key, None)
            self.count += 1
            if self.count % 25 == 0:
                self.flush()

    def request(self, path, file, method='GET', body=None, refresh=False):
        key = self.key(method, path, body)
        target = self.root / file
        if target.exists() and not refresh:
            payload = json.loads(target.read_text())
            if payload.get('success') and payload.get('data') is not None:
                previous = self.meta['requests'].get(key, {})
                self.record(key, method, path, body, file, payload,
                            previous.get('httpStatus', 202 if method == 'POST' and path.endswith('/date-opportunities') else 200),
                            False, previous.get('capturedAt', datetime.fromtimestamp(target.stat().st_mtime, timezone.utc).isoformat()))
                return payload['data']
        encoded = json.dumps(body).encode() if body is not None else None
        status = None
        for attempt in range(5):
            try:
                connection = getattr(self.local, 'connection', None)
                if connection is None:
                    connection = http.client.HTTPSConnection(self.url.netloc, timeout=90)
                    self.local.connection = connection
                headers = {'Accept': 'application/json'}
                if body is not None:
                    headers['Content-Type'] = 'application/json'
                connection.request(method, self.url.path + path, encoded, headers)
                response = connection.getresponse()
                status = response.status
                raw = response.read()
                if status in (429, 502, 503, 504):
                    time.sleep(min(15, 2 ** attempt))
                    continue
                payload = json.loads(raw)
                if status >= 400 or not payload.get('success') or payload.get('data') is None:
                    failure_file = 'errors/' + hashlib.sha256(key.encode()).hexdigest()[:20] + '.json'
                    save(self.root / failure_file, {'request': {'method': method, 'path': path, 'body': body},
                                                   'httpStatus': status, 'response': payload, 'capturedAt': utc()})
                    raise ValueError(f'HTTP {status}: {payload.get("code")} ({failure_file})')
                self.record(key, method, path, body, file, payload, status, True)
                return payload['data']
            except (OSError, http.client.HTTPException) as error:
                if getattr(self.local, 'connection', None):
                    self.local.connection.close()
                    self.local.connection = None
                # Do not blindly replay a POST whose result may already have been accepted.
                if method == 'POST' or attempt == 4:
                    raise RuntimeError(f'{method} {path}: {error}') from error
                time.sleep(min(8, 2 ** attempt))
        raise RuntimeError(f'HTTP {status}: retries exhausted for {path}')

    def parallel(self, tasks):
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {pool.submit(fn): label for label, fn in tasks}
            results = {}
            for future in as_completed(futures):
                label = futures[future]
                try:
                    results[label] = future.result()
                    if len(futures) > 100 and len(results) % 50 == 0:
                        print('PROGRESS', ':'.join(label.split(':')[:2]), f'{len(results)}/{len(futures)}', flush=True)
                    with self.lock:
                        self.meta['issues'].pop(label, None)
                except Exception as error:
                    self.issue(label, error)
            return results

    def poll(self, path, file, field='executionStatus'):
        deadline = time.monotonic() + 600
        data = self.request(path, file)
        while data.get(field) in ('PENDING', 'RUNNING'):
            if time.monotonic() >= deadline:
                raise TimeoutError(path)
            time.sleep(2)
            data = self.request(path, file, refresh=True)
        return data

    def metadata(self, row):
        site_id, code = row['landingSiteId'], row['siteCode']
        folder = f'sites/{site_id:02d}-{safe(code)}'
        site = self.meta['sites'].setdefault(str(site_id), {'landingSiteId': site_id, 'siteCode': code, 'folder': folder})
        site['detail'] = self.request(f'/landing-sites/{site_id}', folder + '/detail.json')
        start_path = f'/landing-sites/{site_id}/date-opportunities'
        accepted = self.request(start_path, folder + '/start.json', 'POST', self.meta['scope']['requestBody'])
        run_id = accepted['analysisRunId']
        site['analysisRunId'] = run_id
        self.flush()
        path = '/analyses/' + quote(run_id, safe='')
        status = self.poll(path, folder + '/status.json')
        site['executionStatus'] = status['executionStatus']
        site['overallResultStatus'] = status.get('overallResultStatus')
        if status['executionStatus'] != 'SUCCEEDED':
            raise ValueError(f'Analysis {run_id}: {status}')
        core = self.parallel([
            ('opportunities:' + code, lambda: self.request(path + '/date-opportunities', folder + '/date-opportunities.json')),
            ('daily:' + code, lambda: self.request(path + '/daily-results', folder + '/daily-results.json')),
            ('default-options:' + code, lambda: self.request(path + '/launch-options', folder + '/launch-options/default.json')),
            ('history:' + code, lambda: self.request(path + '/trajectories', folder + '/trajectory-history.json')),
        ])
        opportunities = core['opportunities:' + code]
        windows = opportunities.get('arrivalWindows')
        if windows is None:
            windows = [w for w in opportunities.get('windows', []) if w['startUtc'] == opportunities.get('earliestTouchdownUtc')]
        arrivals = sorted({w['startUtc'] for w in windows if w.get('surfaceStatus') == 'SATISFIED'})
        site['arrivals'] = arrivals
        candidates = {c['candidateId'] for c in opportunities.get('candidates', [])}
        launches = {}
        def remember(options):
            if options.get('surfaceCandidateId'):
                candidates.add(options['surfaceCandidateId'])
            for launch_site in options.get('launchSites', []):
                for candidate in launch_site.get('candidates', []):
                    launches[candidate['candidateId']] = {
                        'candidateId': candidate['candidateId'], 'launchSiteCode': launch_site['launchSiteCode'],
                        'surfaceCandidateId': options.get('surfaceCandidateId'), 'touchdownUtc': options.get('touchdownUtc'),
                    }
        if 'default-options:' + code in core:
            remember(core['default-options:' + code])
        selected = self.parallel([
            (f'options:{code}:{arrival}', lambda arrival=arrival: self.request(
                path + '/launch-options?' + urlencode({'touchdownUtc': arrival}, quote_via=quote),
                folder + '/launch-options/' + safe(arrival) + '.json'))
            for arrival in arrivals
        ])
        for options in selected.values():
            remember(options)
        site['surfaceCandidateIds'] = sorted(candidates)
        site['launchCandidates'] = sorted(launches.values(), key=lambda c: c['candidateId'])
        site['historicalTrajectories'] = core.get('history:' + code, [])
        self.flush()
        tasks = []
        for candidate in sorted(candidates):
            tasks.append((f'surface:{code}:{candidate}', lambda candidate=candidate: self.request(
                path + '/surface-candidates/' + quote(candidate, safe='') + '/post-landing',
                folder + '/surface/' + safe(candidate) + '.json')))
        for date in sorted({arrival[:10] for arrival in arrivals}):
            tasks.append((f'day:{code}:{date}', lambda date=date: self.request(
                path + '/daily-results?date=' + date, folder + '/daily/' + date + '.json')))
        self.parallel(tasks)
        site['metadataCapturedAt'] = utc()
        self.flush()
        print(f'METADATA {code}: {len(arrivals)} arrivals, {len(launches)} launch candidates, {len(candidates)} surface reports', flush=True)

    def trajectory(self, site, candidate):
        folder, run_id = site['folder'], site['analysisRunId']
        path = '/analyses/' + quote(run_id, safe='')
        candidate_id = candidate['candidateId']
        start_path = path + '/launch-options/' + quote(candidate_id, safe='') + '/trajectory'
        start_file = folder + '/trajectory-requests/' + safe(candidate_id) + '.json'
        if self.key('POST', start_path, None) not in self.meta['requests'] and (self.root / start_file).exists():
            self.request(start_path, start_file, 'POST')
        for existing in site.get('historicalTrajectories', []):
            if existing['candidateId'] == candidate_id and existing.get('executionStatus') == 'SUCCEEDED':
                result = self.request(path + '/trajectories/' + existing['trajectoryRunId'],
                                      folder + '/trajectories/' + existing['trajectoryRunId'] + '.json')
                return result
        result = self.request(path + '/launch-options/' + quote(candidate_id, safe='') + '/trajectory',
                              folder + '/trajectory-requests/' + safe(candidate_id) + '.json', 'POST')
        trajectory_id = result['trajectoryRunId']
        result = self.poll(path + '/trajectories/' + quote(trajectory_id, safe=''),
                           folder + '/trajectories/' + safe(trajectory_id) + '.json')
        if (result.get('analysisRunId') != run_id or result.get('candidateId') != candidate_id or
            result.get('surfaceCandidateId') != candidate.get('surfaceCandidateId') or
            result.get('proposedLandingUtc') != candidate.get('touchdownUtc')):
            raise ValueError(f'Trajectory identity mismatch: {candidate_id}')
        return result

    def trajectories(self):
        for site in self.meta['sites'].values():
            code, folder = site['siteCode'], site['folder']
            results = self.parallel([
                (f'trajectory:{code}:{c["candidateId"]}', lambda c=c: self.trajectory(site, c))
                for c in site.get('launchCandidates', [])
            ])
            # Retain every previously exposed historical trajectory, including failures.
            path = '/analyses/' + site['analysisRunId']
            self.parallel([
                (f'history-result:{code}:{t["trajectoryRunId"]}', lambda t=t: self.poll(
                    path + '/trajectories/' + t['trajectoryRunId'],
                    folder + '/trajectories/' + t['trajectoryRunId'] + '.json'))
                for t in site.get('historicalTrajectories', [])
            ])
            site['trajectoryResults'] = [{k: result.get(k) for k in (
                'candidateId', 'trajectoryRunId', 'executionStatus', 'status', 'reason', 'surfaceCandidateId', 'proposedLandingUtc')}
                for result in results.values()]
            site['trajectoriesCapturedAt'] = utc()
            self.flush()
            usable = sum(r.get('status') == 'PRELIMINARY' for r in results.values())
            print(f'TRAJECTORIES {code}: {len(results)}/{len(site.get("launchCandidates", []))}, {usable} PRELIMINARY', flush=True)

    def finish(self):
        sites = list(self.meta['sites'].values())
        expected_sites = len(json.loads((self.root / 'landing-sites.json').read_text())['data'])
        self.meta['summary'] = {
            'landingSites': len(sites), 'expectedLandingSites': expected_sites,
            'arrivalSelections': sum(len(s.get('arrivals', [])) for s in sites),
            'launchCandidates': sum(len(s.get('launchCandidates', [])) for s in sites),
            'trajectoryResults': sum(len(s.get('trajectoryResults', [])) for s in sites),
            'trajectoryOutcomes': {},
            'capturedRequests': len(self.meta['requests']), 'collectionIssues': len(self.meta['issues']),
            'responseBytes': sum((self.root / r['file']).stat().st_size for r in self.meta['requests'].values()),
        }
        for site in sites:
            for trajectory in site.get('trajectoryResults', []):
                key = str(trajectory.get('status')) + '/' + str(trajectory.get('executionStatus'))
                counts = self.meta['summary']['trajectoryOutcomes']
                counts[key] = counts.get(key, 0) + 1
        self.meta['complete'] = (not self.meta['issues'] and len(sites) == expected_sites and
                                 all('metadataCapturedAt' in s and 'trajectoriesCapturedAt' in s for s in sites) and
                                 self.meta['summary']['launchCandidates'] == self.meta['summary']['trajectoryResults'])
        self.meta['finishedAt'] = utc()
        self.flush()
        print(json.dumps(self.meta['summary'], ensure_ascii=False), flush=True)
        return self.meta['complete']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default=os.environ.get('EXPO_PUBLIC_API_BASE_URL'))
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1] / 'src/mocks/mission')
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=3)
    parser.add_argument('--metadata-only', action='store_true')
    args = parser.parse_args()
    if not args.base_url:
        parser.error('Set EXPO_PUBLIC_API_BASE_URL or pass --base-url')
    capture = Capture(args.base_url, args.output, args.workers)
    try:
        rows = capture.request('/landing-sites', 'landing-sites.json')
        # Preserve site data first, before the more numerous trajectory calculations.
        for row in rows:
            try:
                capture.metadata(row)
                capture.meta['issues'].pop('site:' + row['siteCode'], None)
            except Exception as error:
                capture.issue('site:' + row['siteCode'], error)
        if not args.metadata_only:
            capture.trajectories()
        complete = capture.finish()
    finally:
        capture.flush()
    return 0 if complete or args.metadata_only else 1


if __name__ == '__main__':
    raise SystemExit(main())
