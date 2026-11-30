#!/usr/bin/env python3
"""Check snapshot integrity and coverage without making any server requests."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
from urllib.parse import quote, urlencode

root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / 'src/mocks/mission'
manifest = json.loads((root / 'manifest.json').read_text())
errors = []
counts = {'requests': 0, 'landingSites': 0, 'arrivalSelections': 0, 'launchCandidates': 0,
          'surfaceReports': 0, 'trajectoryResults': 0, 'preliminaryTrajectories': 0, 'unavailableTrajectories': 0}


def check(condition, message):
    if not condition:
        errors.append(message)


def request(method, path, body=None):
    key = method + ' ' + path + ((' ' + json.dumps(body, sort_keys=True, separators=(',', ':'))) if body is not None else '')
    entry = manifest['requests'].get(key)
    if entry is None:
        errors.append('Missing request: ' + key)
        return None
    return json.loads((root / entry['file']).read_text())['data']


def normalize_days(rows):
    return [{**day, 'visibilityWindows': sorted(day['visibilityWindows'], key=lambda w: json.dumps(w, sort_keys=True))
             if isinstance(day.get('visibilityWindows'), list) else day.get('visibilityWindows')} for day in rows]


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


for key, entry in manifest['requests'].items():
    try:
        data = (root / entry['file']).read_bytes()
        check(hashlib.sha256(data).hexdigest() == entry['sha256'], 'Hash mismatch: ' + key)
        envelope = json.loads(data)
        check(envelope.get('success') is True and envelope.get('data') is not None, 'Invalid envelope: ' + key)
        check(200 <= entry['httpStatus'] < 300, 'Invalid HTTP status: ' + key)
        counts['requests'] += 1
    except (OSError, ValueError, KeyError) as error:
        errors.append(key + ': ' + str(error))

indexed_files = {entry['file'] for entry in manifest['requests'].values()}
response_files = {p.relative_to(root).as_posix() for p in (root / 'sites').rglob('*.json')} | {'landing-sites.json'}
check(indexed_files == response_files, 'Response files missing from index: ' + str(sorted(response_files - indexed_files)))

rows = request('GET', '/landing-sites') or []
check({str(r['landingSiteId']) for r in rows} == set(manifest['sites']), 'Landing-site coverage mismatch')
for row in rows:
    site_id, code = row['landingSiteId'], row['siteCode']
    try:
        site = manifest['sites'][str(site_id)]
        detail = request('GET', f'/landing-sites/{site_id}')
        check(detail['landingSiteId'] == site_id and detail['siteCode'] == code, f'{code}: detail identity')
        accepted = request('POST', f'/landing-sites/{site_id}/date-opportunities', manifest['scope']['requestBody'])
        run = accepted['analysisRunId']
        check(site['analysisRunId'] == run, f'{code}: analysis identity')
        path = '/analyses/' + quote(run, safe='')
        status = request('GET', path)
        check(status['analysisRunId'] == run and status['landingSiteId'] == site_id and status['executionStatus'] == 'SUCCEEDED', f'{code}: analysis status')
        opportunities = request('GET', path + '/date-opportunities')
        check(opportunities['analysisRunId'] == run, f'{code}: opportunities identity')
        windows = opportunities.get('arrivalWindows')
        if windows is None:
            windows = [w for w in opportunities['windows'] if w['startUtc'] == opportunities.get('earliestTouchdownUtc')]
        dates = sorted({w['startUtc'] for w in windows if w.get('surfaceStatus') == 'SATISFIED'})
        check(site['arrivals'] == dates, f'{code}: arrival date coverage')
        daily = request('GET', path + '/daily-results')
        for date in {date[:10] for date in dates}:
            day = request('GET', path + '/daily-results?date=' + date)
            check(normalize_days(day) == normalize_days([d for d in daily if d['analysisDate'] == date]), f'{code}: daily result mismatch at {date}')
        options = [request('GET', path + '/launch-options')]
        for date in dates:
            selected = request('GET', path + '/launch-options?' + urlencode({'touchdownUtc': date}, quote_via=quote))
            check(instant(selected['touchdownUtc']) == instant(date) and selected.get('surfaceCandidateId'), f'{code}: selected touchdown mismatch at {date}')
            options.append(selected)
        surfaces = {c['candidateId'] for c in opportunities['candidates']}
        launches = {}
        for option in options:
            check(option['analysisRunId'] == run and option['landingSiteId'] == site_id, f'{code}: launch option identity')
            if option.get('surfaceCandidateId'):
                surfaces.add(option['surfaceCandidateId'])
            for launch_site in option.get('launchSites', []):
                for candidate in launch_site.get('candidates', []):
                    check(instant(candidate['proposedLandingUtc']) == instant(option['touchdownUtc']), f'{code}: launch touchdown mismatch')
                    selection = (option.get('surfaceCandidateId'), option['touchdownUtc'])
                    old = launches.get(candidate['candidateId'])
                    check(old is None or old == selection, f'{code}: ambiguous launch candidate ID')
                    launches[candidate['candidateId']] = selection
        check(set(site['surfaceCandidateIds']) == surfaces, f'{code}: surface candidate coverage')
        for surface_id in surfaces:
            report = request('GET', path + '/surface-candidates/' + quote(surface_id, safe='') + '/post-landing')
            check(report['siteId'] == code and report['surfaceCandidateId'] == surface_id, f'{code}: surface identity {surface_id}')
            check((instant(report['surfaceEndUtc']) - instant(report['touchdownUtc'])).total_seconds() == 48 * 3600, f'{code}: surface duration {surface_id}')
            check(bool(report['samples']), f'{code}: empty surface observations {surface_id}')
            counts['surfaceReports'] += 1
        check({c['candidateId'] for c in site['launchCandidates']} == set(launches), f'{code}: launch candidate coverage')
        results = {t['candidateId']: t for t in site.get('trajectoryResults', [])}
        check(set(results) == set(launches), f'{code}: trajectory coverage')
        for candidate_id, (surface_id, touchdown) in launches.items():
            summary = results.get(candidate_id)
            if summary is None:
                continue
            trajectory = request('GET', path + '/trajectories/' + quote(summary['trajectoryRunId'], safe=''))
            check(trajectory['analysisRunId'] == run and trajectory['candidateId'] == candidate_id and trajectory['surfaceCandidateId'] == surface_id and instant(trajectory['proposedLandingUtc']) == instant(touchdown), f'{code}: trajectory identity {candidate_id}')
            check(trajectory['executionStatus'] in ('SUCCEEDED', 'FAILED'), f'{code}: unfinished trajectory {candidate_id}')
            if trajectory['executionStatus'] == 'SUCCEEDED' and trajectory['status'] == 'PRELIMINARY':
                check(bool(trajectory['samples']), f'{code}: empty trajectory {candidate_id}')
                check(trajectory['frame'] == 'ICRF' and trajectory['origin'] == 'EARTH' and trajectory['segment'] == 'TLI_TO_LUNAR_ARRIVAL' and trajectory['arrivalTarget'] == 'MOON_EARTH_FACING_OFFSET_2000_KM_FROM_CENTER', f'{code}: unsupported trajectory metadata {candidate_id}')
                check(all(len(s['positionKm']) == 3 and len(s['velocityKmS']) == 3 for s in trajectory['samples']), f'{code}: invalid trajectory vectors {candidate_id}')
                counts['preliminaryTrajectories'] += 1
            else:
                counts['unavailableTrajectories'] += 1
            counts['trajectoryResults'] += 1
        request('GET', path + '/trajectories')
        counts['landingSites'] += 1
        counts['arrivalSelections'] += len(dates)
        counts['launchCandidates'] += len(launches)
    except (OSError, ValueError, KeyError, TypeError) as error:
        errors.append(code + ': ' + str(error))

check(not manifest['issues'], 'Collector reported unresolved issues')
check(manifest['complete'] is True, 'Collector has not marked this snapshot complete')
report = {'passed': not errors, 'counts': counts, 'errors': errors}
print(json.dumps(report, ensure_ascii=False, indent=2))
raise SystemExit(0 if not errors else 1)
