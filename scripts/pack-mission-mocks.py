#!/usr/bin/env python3
"""Build the bundled mission data from a verified server snapshot."""
import gzip
import hashlib
import json
from pathlib import Path
import struct
from urllib.parse import quote

root = Path(__file__).resolve().parents[1]
source = root / 'src/mocks/mission'
output = root / 'src/mocks/mission-pack'
manifest = json.loads((source / 'manifest.json').read_bytes())
if not manifest['complete']:
    raise SystemExit('The source snapshot is incomplete.')

output.mkdir(exist_ok=True)
assets = {}


def read(method, path):
    entry = manifest['requests'][method + ' ' + path]
    return json.loads((source / entry['file']).read_bytes())['data']


def packed_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def write(name, content):
    filename = name + '.mission'
    (output / filename).write_bytes(gzip.compress(content, compresslevel=6, mtime=0))
    assets[name] = filename


def pack_trajectory(samples):
    previous = [0] * 6
    data = bytearray()
    for sample in samples:
        elapsed = sample['elapsedSeconds']
        assert int(elapsed) == elapsed
        values = [round(x * 1000) for x in sample['positionKm']]
        values += [round(x * 1_000_000) for x in sample['velocityKmS']]
        data.extend(struct.pack('<7i', int(elapsed), *(v - p for v, p in zip(values, previous))))
        previous = values
    return data


def pack_surface(report):
    samples = report.pop('samples')
    first = samples[0]['elapsedSeconds']
    for index, sample in enumerate(samples):
        assert sample['elapsedSeconds'] == first + index * report['sampleStepSeconds']
    report['firstElapsed'] = first
    report['samples'] = [
        [sample[body][key] for body in ('sun', 'earth') for key in ('azimuthDeg', 'elevationDeg', 'visible')]
        for sample in samples
    ]
    return report


def main():
    runs, by_digest, groups = {}, {}, {}
    sites = read('GET', '/landing-sites')
    write('landing-sites', packed_json(sites))
    for site in manifest['sites'].values():
        site_id, run = site['landingSiteId'], site['analysisRunId']
        runs[run] = site_id
        base = '/analyses/' + run
        folder = source / site['folder']
        start = json.loads((folder / 'start.json').read_bytes())['data']
        results = {
            'GET ' + base: read('GET', base),
            'GET ' + base + '/date-opportunities': read('GET', base + '/date-opportunities'),
            'GET ' + base + '/trajectories': read('GET', base + '/trajectories'),
            'POST /landing-sites/' + str(site_id) + '/date-opportunities': start,
            'GET /landing-sites/' + str(site_id): read('GET', '/landing-sites/' + str(site_id)),
        }
        default_path = base + '/launch-options'
        options_paths = [default_path] + [
            default_path + '?touchdownUtc=' + quote(date, safe='') for date in site['arrivals']
        ]
        surface_ids, dates = set(), set()
        for path in options_paths:
            options = read('GET', path)
            results['GET ' + path] = options
            if options.get('touchdownUtc'):
                assert options['surfaceCandidateId']
                surface_ids.add(options['surfaceCandidateId'])
                dates.add(options['touchdownUtc'][:10])
        for surface_id in sorted(surface_ids):
            path = base + '/surface-candidates/' + quote(surface_id, safe='') + '/post-landing'
            results['GET ' + path] = pack_surface(read('GET', path))
        for date in sorted(dates):
            path = base + '/daily-results?date=' + date
            if 'GET ' + path in manifest['requests']:
                rows = read('GET', path)
            else:
                rows = [row for row in read('GET', base + '/daily-results') if row['analysisDate'] == date]
            results['GET ' + path] = rows

        trajectories = {}
        for entry in sorted(site['trajectoryResults'], key=lambda row: row['candidateId']):
            path = base + '/trajectories/' + entry['trajectoryRunId']
            trajectory = read('GET', path)
            samples = trajectory.pop('samples')
            assert len(samples) >= 2 and samples[0]['elapsedSeconds'] == 0
            payload = pack_trajectory(samples)
            digest = hashlib.sha256(payload).digest()
            if digest not in by_digest:
                group = 'flight-' + str(site_id) + '-' + trajectory['proposedLandingUtc'][:10]
                chunk = groups.setdefault(group, bytearray())
                by_digest[digest] = [group, len(chunk), len(samples)]
                chunk.extend(payload)
            record = [trajectory, *by_digest[digest]]
            trajectories['GET ' + path] = record
            post = base + '/launch-options/' + quote(trajectory['candidateId'], safe='') + '/trajectory'
            trajectories['POST ' + post] = record
        write('site-' + str(site_id), packed_json({'results': results, 'trajectories': trajectories}))

    for name, payload in sorted(groups.items()):
        write(name, payload)
    index = ['// Generated by scripts/pack-mission-mocks.py.']
    index.append('export const runs: Record<string, number> = ' + packed_json(runs).decode() + ';')
    index.append('export const assets: Record<string, number> = {')
    index.extend(f"  '{name}': require('./{filename}')," for name, filename in sorted(assets.items()))
    index.append('};')
    (output / 'index.ts').write_text('\n'.join(index) + '\n')
    assert len(runs) == manifest['summary']['landingSites']
    print(f'{len(assets)} asset files, {len(by_digest)} distinct trajectories, '
          f'{sum((output / filename).stat().st_size for filename in assets.values()):,} compressed bytes')


if __name__ == '__main__':
    main()
