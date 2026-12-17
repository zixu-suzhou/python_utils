import json
import os
import re
import subprocess
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from zoneinfo import ZoneInfo

from .common import digest, save

BUCKET = 'cos-arena-j6m-yinglong-fnc-raw-1311437600'
GATEWAY = '10.174.3.27'
SUFFIX = '.cos.ap-shanghai-adc.myqcloud.com'
INCIDENT = re.compile(r'(?P<vin>\d{5}C)_(?P<date>\d{14})(?P<fraction>\d{0,6})')
ROOTS = [f'{prefix}{scene}/{kind}/' for prefix in ('not_desensitized/', 'scenario/not_desensitized/')
         for scene in ('driving', 'parking') for kind in ('soc_rosbag_incident', 'soc_rosbag')]
ROOTS += ['not_desensitized/soc_rosbag_incident/', 'not_desensitized/soc_rosbag/']


def incident_time(value):
    match = INCIDENT.fullmatch(value)
    if not match:
        raise ValueError('invalid incident ID: ' + value)
    dt = datetime.strptime(match['date'], '%Y%m%d%H%M%S').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    return Decimal(int(dt.timestamp())) + Decimal('0.' + (match['fraction'] or '0'))


def bag_header(path):
    with Path(path).open('rb') as f:
        if f.read(13) != b'#ROSBAG V2.0\n':
            raise ValueError('invalid ROS1 bag header: ' + str(path))


def classify(value):
    p = Path(value).expanduser()
    if p.is_file():
        bag_header(p)
        return 'local', p.resolve()
    incident_time(value)
    return 'incident', value


def associate(value, candidates):
    wanted = incident_time(value)
    fraction = INCIDENT.fullmatch(value)['fraction']
    quantum = Decimal(10) ** -len(fraction)
    exact, covered = [], []
    for item in candidates:
        meta = item['metadata']
        tags = meta.get('tags', [])
        if any(Decimal(str(t['measurement'])).quantize(quantum, rounding=ROUND_DOWN) == wanted for t in tags if 'measurement' in t):
            exact.append(item)
        if not tags and Decimal(str(meta.get('startTime', 'Infinity'))) <= wanted <= Decimal(str(meta.get('endTime', '-Infinity'))):
            covered.append(item)
    if exact:
        return exact, 'exact_tag'
    if covered:
        return covered, 'window_coverage_only'
    raise ValueError('no exact tag or untagged covering window for ' + value)


def valid_cache(path, receipt, key, size):
    path = Path(path)
    return (path.is_file() and receipt.get('key') == key and receipt.get('bytes') == size == path.stat().st_size
            and receipt.get('sha256') == digest(path))


class Arena:
    def __init__(self, cache):
        self.cache = Path(cache)
        self._client = None
        self.inventory = {}
        self.downloads = []

    @property
    def client(self):
        if self._client is None:
            if not os.environ.get('COS_SECRET_ID') or not os.environ.get('COS_SECRET_KEY'):
                raise ValueError('COS_SECRET_ID and COS_SECRET_KEY are required for incident inputs')
            import socket
            from qcloud_cos import CosConfig, CosS3Client
            original = socket.getaddrinfo
            socket.getaddrinfo = lambda host, *a, **k: original(GATEWAY if isinstance(host, str) and host.endswith(SUFFIX) else host, *a, **k)
            os.environ['NO_PROXY'] = os.environ['no_proxy'] = '*'
            self._client = CosS3Client(CosConfig(Region='ap-shanghai-adc', SecretId=os.environ['COS_SECRET_ID'],
                                               SecretKey=os.environ['COS_SECRET_KEY'], Scheme='https', Proxies={}))
        return self._client

    def objects(self, prefix, directories=False):
        values, marker = [], ''
        while True:
            args = dict(Bucket=BUCKET, Prefix=prefix, Marker=marker, MaxKeys=1000)
            if directories:
                args['Delimiter'] = '/'
            response = self.client.list_objects(**args)
            values.extend(response.get('CommonPrefixes' if directories else 'Contents', []))
            if str(response.get('IsTruncated', 'false')).lower() != 'true':
                return values
            marker = response['NextMarker']

    def json_object(self, key):
        import json
        raw = self.client.get_object(Bucket=BUCKET, Key=key)['Body'].get_raw_stream().read()
        return json.loads(raw, parse_float=Decimal)

    def candidates(self, value):
        match = INCIDENT.fullmatch(value)
        dt = datetime.strptime(match['date'], '%Y%m%d%H%M%S').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        days = {dt.strftime('%Y/%m/%d'), (dt - timedelta(minutes=5)).strftime('%Y/%m/%d')}
        cache_key = match['vin'], tuple(sorted(days))
        if cache_key not in self.inventory:
            folders = []
            for root in ROOTS:
                for day in sorted(days):
                    folders.extend(x['Prefix'] for x in self.objects(f'{root}{day}/{match["vin"]}/', True))
            self.inventory[cache_key] = sorted(set(folders))
        found = []
        for folder in self.inventory[cache_key]:
            stamp = folder.rstrip('/').rsplit('/', 1)[1]
            try:
                start = datetime.strptime(stamp, '%Y%m%d%H%M%S').replace(tzinfo=dt.tzinfo)
            except ValueError:
                continue
            if not dt - timedelta(minutes=5) <= start <= dt:
                continue
            objects = {r['Key']: int(r['Size']) for r in self.objects(folder)}
            metadata = next((k for k in objects if k.endswith('_mtmeta.json')), None)
            if metadata:
                found.append(dict(folder=folder, files=objects, metadata=self.json_object(metadata)))
        return found

    def fetch(self, key, size, directory):
        import json
        target = directory / key.rsplit('/', 1)[1]
        receipt_path = target.with_name(target.name + '.receipt.json')
        if target.exists():
            receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
            if not valid_cache(target, receipt, key, size):
                raise ValueError('cache collision or corrupt file: ' + str(target))
            self.downloads.append(dict(path=str(target), reused=True, **receipt))
            return target
        directory.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + '.part')
        if partial.exists():
            raise ValueError('unfinished download exists: ' + str(partial))
        url = self.client.get_presigned_download_url(Bucket=BUCKET, Key=key, Expired=3600)
        host = f'{BUCKET}{SUFFIX}'
        result = subprocess.run(['curl', '--fail', '--silent', '--show-error', '--noproxy', '*', '--resolve', f'{host}:443:{GATEWAY}',
                                 '--connect-timeout', '20', '--max-time', '600', '-o', str(partial), url], capture_output=True)
        if result.returncode:
            raise ValueError(f'COS download failed (curl={result.returncode}): {target.name}')
        if partial.stat().st_size != size:
            raise ValueError('download size mismatch: ' + target.name)
        if target.suffix == '.bag':
            bag_header(partial)
        receipt = dict(key=key, bytes=size, sha256=digest(partial))
        os.link(partial, target)
        partial.unlink()
        save(receipt_path, receipt)
        self.downloads.append(dict(path=str(target), reused=False, **receipt))
        return target

    def resolve(self, value, supports):
        matched, mode = associate(value, self.candidates(value))
        paths, associations = [], []
        for item in matched:
            meta = item['metadata']
            package = str(meta['packageId'])
            if not re.fullmatch(r'\d{5}C_\d{14,20}', package):
                raise ValueError('unsafe or unsupported packageId')
            directory = self.cache / package
            objects = item['files']
            for key, size in objects.items():
                if key.endswith(('_mtmeta.json', '_asw_version_info.json', '_models.json')):
                    self.fetch(key, size, directory)
            selected, reason = None, ''
            for suffix in ('_mini.bag', '_mt.bag'):
                keys = [k for k in objects if k.endswith(suffix)]
                if len(keys) > 1:
                    raise ValueError('ambiguous bag in resolved package')
                if keys:
                    selected = self.fetch(keys[0], objects[keys[0]], directory)
                    if supports(selected) or suffix == '_mt.bag':
                        break
                    reason = 'mini missing required topics; selected same-package mt'
            if selected is None:
                raise ValueError('resolved package has no mini/mt bag')
            paths.append(selected)
            associations.append(dict(requested_id=value, package_id=package, folder=item['folder'], association=mode, reason=reason,
                                     metadata=json.loads(json.dumps(meta, default=str)), path=str(selected)))
        return paths, associations
