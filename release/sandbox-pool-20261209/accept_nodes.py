"""Temporary sandbox startup acceptance on two cordoned nodes. No pool changes.

Run on the Kubernetes administration host with Python 3.12. Uses fresh QA directories and a synthetic API
key, never copies production credential environment or submits model tasks.
"""
import copy
import ipaddress
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import uuid

NAMESPACE = 'deer-flow'
from release_site import read_profile

SITE = read_profile()
NODES = SITE["new_nodes"]
PRIMARY = SITE["sandbox_image"]
HOST = SITE["ppt_repository"] + "@sha256:" + SITE["ppt_repo_digest"]
IDS = {"sandbox": [SITE["sandbox_image_id"]],
       "ppt-master-agent-host": [SITE["ppt_repo_digest"], SITE["ppt_image_id"]]}
SAFE_ENV = {'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE',
            'NODE_EXTRA_CA_CERTS', 'OPENSSL_CONF', 'TZ', 'LANG', 'LC_ALL'}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def emit(stage, **values):
    print(json.dumps(dict(stage=stage, **values)), flush=True)


def ready(pod):
    return not pod['metadata'].get('deletionTimestamp') and any(
        c.get('type') == 'Ready' and c.get('status') == 'True'
        for c in pod.get('status', {}).get('conditions', []))


def build_probe(template, node, name, prefix, token, api_key):
    original = template['spec']
    by_name = {c['name']: c for c in original['containers']}
    require(set(by_name) == {'sandbox', 'ppt-master-agent-host'}, 'UNEXPECTED_SANDBOX_CONTAINERS')
    require(by_name['sandbox']['image'] == PRIMARY and by_name['ppt-master-agent-host']['image'] == HOST,
            'LIVE_TEMPLATE_IMAGE_DRIFT')
    volumes = {v['name']: v for v in original['volumes']}
    used_volumes = set()
    containers = []
    for cname in ('sandbox', 'ppt-master-agent-host'):
        old = by_name[cname]
        # No envFrom, production API keys, thread identifiers or service account projection.
        c = {k: copy.deepcopy(old[k]) for k in ('name', 'image', 'command', 'args', 'ports',
             'resources', 'securityContext', 'startupProbe', 'readinessProbe', 'livenessProbe') if k in old}
        c['imagePullPolicy'] = 'Never'
        require('readinessProbe' in c, 'LIVE_TEMPLATE_MISSING_READINESS')
        c['env'] = [copy.deepcopy(e) for e in old.get('env', [])
                    if e['name'] in SAFE_ENV and 'value' in e]
        c['env'] += [{'name': 'SANDBOX_API_KEY', 'value': api_key}]
        if cname == 'ppt-master-agent-host':
            c['env'] += [{'name': 'PPT_MASTER_AGENT_HOST_PORT', 'value': '8788'},
                        {'name': 'PPT_MASTER_TEMP_ROOT', 'value': '/mnt/user-data/workspace/.ppt-master-agent/tmp'},
                        {'name': 'TMPDIR', 'value': '/mnt/user-data/workspace/.ppt-master-agent/tmp'}]
        mounts = []
        for mount in old.get('volumeMounts', []):
            path = mount['mountPath']
            if path.startswith('/var/run/secrets/kubernetes.io/'):
                continue
            if path == '/mnt/skills/legacy' and mount.get('readOnly'):
                continue
            require(path in ('/mnt/skills/public', '/mnt/skills/custom', '/mnt/user-data',
                             '/etc/deerflow-ca', '/etc/deerflow-openssl'), 'UNEXPECTED_SANDBOX_MOUNT')
            m = copy.deepcopy(mount)
            require('subPathExpr' not in m, 'UNEXPECTED_DYNAMIC_SUBPATH')
            if path == '/mnt/user-data':
                require(m['name'] == 'user-data', 'USERDATA_VOLUME_NAME_DRIFT')
                m['subPath'] = prefix + '/user-data'
            elif path == '/mnt/skills/custom':
                require(m['name'] == 'user-data', 'CUSTOM_VOLUME_NAME_DRIFT')
                m['subPath'] = prefix + '/custom'
                m['readOnly'] = True
            else:
                require(m.get('readOnly'), 'SHARED_REFERENCE_MOUNT_NOT_READ_ONLY')
            mounts.append(m)
            used_volumes.add(m['name'])
        require({'/mnt/user-data', '/mnt/skills/custom', '/mnt/skills/public'} <=
                {m['mountPath'] for m in mounts}, 'MISSING_REQUIRED_MOUNTS')
        c['volumeMounts'] = mounts
        containers.append(c)
    selected = [copy.deepcopy(volumes[n]) for n in sorted(used_volumes)]
    for volume in selected:
        require(set(volume) <= {'name', 'persistentVolumeClaim', 'secret', 'configMap'}, 'UNEXPECTED_VOLUME_TYPE')
    require(volumes['user-data']['persistentVolumeClaim']['claimName'] == 'deer-flow-userdata-rwx-pvc',
            'USERDATA_CLAIM_DRIFT')
    require(volumes['skills-public']['persistentVolumeClaim']['claimName'] == 'deer-flow-skills-rwx-pvc',
            'SKILLS_CLAIM_DRIFT')
    init_code = '''from pathlib import Path
import os
root=Path('/mnt/qa-home') / PREFIX
assert root.parent == Path('/mnt/qa-home') and root.name.startswith('.node-acceptance-')
root.mkdir(mode=0o755, exist_ok=False)
(root / '.qa-owner').write_text(TOKEN)
for suffix in ('custom','user-data','user-data/workspace','user-data/uploads','user-data/outputs'):
 p=root/suffix; p.mkdir(parents=True,exist_ok=True); p.chmod(0o777)
p=root/'user-data/workspace/.ppt-master-agent/tmp'; p.mkdir(parents=True); p.chmod(0o700)
'''
    init_code = 'PREFIX=' + repr(prefix) + '\nTOKEN=' + repr(token) + '\n' + init_code
    return {'apiVersion': 'v1', 'kind': 'Pod',
            'metadata': {'name': name, 'namespace': NAMESPACE,
                         'labels': {'app': 'sandbox-node-acceptance', 'qa-token': token}},
            'spec': {'nodeName': node, 'restartPolicy': 'Never', 'activeDeadlineSeconds': 600,
                     'terminationGracePeriodSeconds': 15, 'automountServiceAccountToken': False,
                     'enableServiceLinks': False, 'containers': containers, 'volumes': selected,
                     'initContainers': [{'name': 'prepare-qa-data', 'image': PRIMARY,
                         'imagePullPolicy': 'Never', 'command': ['python3', '-c', init_code],
                         'resources': {'requests': {'cpu': '10m', 'memory': '32Mi'},
                                       'limits': {'cpu': '100m', 'memory': '128Mi'}},
                         'securityContext': {'runAsUser': 0, 'allowPrivilegeEscalation': False},
                         'volumeMounts': [{'name': 'user-data', 'mountPath': '/mnt/qa-home'}]}]}}


def main():
    require(os.name == 'posix', 'RUN_ON_ADMIN_HOST')
    os.umask(0o077)
    record = Path(tempfile.mkdtemp(prefix='df-sandbox-accept-', dir=SITE["operator_home"]))
    emit('RECORD', record=str(record))
    kube = ['kubectl', '--kubeconfig', str(Path(SITE["operator_home"]) / ".kube/config"), '--context',
            SITE["context"], '--request-timeout=25s', '-n', NAMESPACE]
    if os.geteuid() == 0:
        kube = ['sudo', '-n',  '-u', SITE["operator"], '--'] + kube
    token = uuid.uuid4().hex
    api_key = secrets.token_hex(24)
    result = dict(record=str(record), passed=False, token=token,
                  node_pool_modified=False, nodes_uncordoned=False, model_called=False,
                  production_credentials_copied=False, temporary_pods_created=[], nodes=[], cleanup=[])
    created = []
    prefixes = []

    def call(label, args, data=None, timeout=40, check=True):
        p = subprocess.run(kube + args, input=data, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
        if p.returncode:
            (record / (label + '.PRIVATE.err')).write_bytes(p.stderr)
            require(not check, label + '_FAILED_SEE_PRIVATE_LOG')
        return p

    def get(args):
        return json.loads(call('get', ['get'] + args + ['-o', 'json']).stdout)

    def create(pod):
        name = pod['metadata']['name']
        call('dry-run-' + name, ['create', '--dry-run=server', '-f', '-', '-o', 'name'],
             json.dumps(pod).encode())
        # Record attempted names as well, so ambiguous API timeouts are cleaned up.
        created.append(name)
        call('create-' + name, ['create', '-f', '-', '-o', 'name'], json.dumps(pod).encode())
        result['temporary_pods_created'].append(name)

    def delete(name):
        p = call('lookup-cleanup', ['get', 'pod', name, '--ignore-not-found', '-o', 'json'])
        if not p.stdout.strip():
            return
        pod = json.loads(p.stdout)
        require(pod['metadata'].get('labels', {}).get('qa-token') == token, 'CLEANUP_POD_OWNER_MISMATCH')
        call('delete-' + name, ['delete', 'pod', name, '--wait=true', '--timeout=90s'], timeout=100)
        result['cleanup'].append({'pod': name, 'deleted': True})

    try:
        for node, ip in NODES.items():
            obj = get(['node', node])
            require(obj['spec'].get('unschedulable'), 'NODE_MUST_REMAIN_CORDONED_' + node)
            require(any(x['type'] == 'InternalIP' and x['address'] == ip
                        for x in obj['status']['addresses']), 'NODE_IDENTITY_MISMATCH')
            require(any(x['type'] == 'Ready' and x['status'] == 'True'
                        for x in obj['status']['conditions']), 'NODE_NOT_READY')
        pods = get(['pods'])['items']
        candidates = [p for p in pods if ready(p) and
                      not p['metadata'].get('labels', {}).get('df-warm-role') and
                      any(v.get('name') == 'user-data' and 'persistentVolumeClaim' in v
                          for v in p['spec'].get('volumes', [])) and
                      {c['name'] for c in p['spec']['containers']} == {'sandbox', 'ppt-master-agent-host'}
                      and (p['metadata'].get('labels', {}).get('app') == 'deer-flow-sandbox'
                           or 'sandbox-id' in p['metadata'].get('labels', {}))]
        require(candidates, 'NO_READY_LIVE_SANDBOX_TEMPLATE')
        template = sorted(candidates, key=lambda p: p['metadata']['name'])[0]
        gateways = [p for p in pods if ready(p) and
                    p['metadata'].get('labels', {}).get('app') == 'gateway' and
                    any(c['name'] == 'gateway' for c in p['spec']['containers'])]
        require(gateways, 'NO_READY_GATEWAY_FOR_CONNECTIVITY_PROBE')
        gateway = gateways[0]['metadata']['name']
        result['template_pod'] = template['metadata']['name']
        result['gateway_probe_pod'] = gateway
        for ordinal, node in enumerate(NODES, 1):
            name = 'sandbox-qa-' + str(ordinal) + '-' + token[:10]
            prefix = '.node-acceptance-' + token + '-' + str(ordinal)
            manifest = build_probe(template, node, name, prefix, token, api_key)
            prefixes.append(prefix)
            create(manifest)
            emit('WAIT_STARTUP', node=node, pod=name)
            deadline = time.monotonic() + 420
            last_report = 0
            while True:
                pod = get(['pod', name])
                status = pod.get('status', {})
                if ready(pod):
                    break
                require(status.get('phase') not in ('Failed', 'Succeeded'), 'PROBE_TERMINATED_' + node)
                require(time.monotonic() < deadline, 'STARTUP_TIMEOUT_' + node)
                if time.monotonic() - last_report >= 30:
                    emit('STARTUP_PROGRESS', node=node, phase=status.get('phase'),
                         containers=[{'name': x['name'], 'ready': x.get('ready'),
                                      'state': list(x.get('state', {}))}
                                     for x in status.get('containerStatuses', [])])
                    last_report = time.monotonic()
                time.sleep(5)
            statuses = {c['name']: c for c in status['containerStatuses']}
            require(set(statuses) == set(IDS), 'CONTAINER_STATUS_MISSING')
            for cname, expected in IDS.items():
                require(any(statuses[cname]['imageID'].endswith('sha256:' + h) for h in expected),
                        'RUNTIME_IMAGE_IDENTITY_MISMATCH')
                require(statuses[cname].get('restartCount', 0) == 0, 'PROBE_CONTAINER_RESTARTED')
                code = """import json,socket
from pathlib import Path
socket.getaddrinfo('kubernetes.default.svc',443)
assert Path('/mnt/skills/public').is_dir() and Path('/mnt/skills/custom').is_dir()
with (Path('/mnt/skills/public')/'ppt-master'/'SKILL.md').open('rb') as stream:
 assert stream.read(1)
for name in ('workspace','uploads','outputs'):
 p=Path('/mnt/user-data')/name/('.node-qa-'+TOKEN)
 p.write_text(TOKEN); assert p.read_text()==TOKEN; p.unlink()
print(json.dumps({'dns':True,'shared_directory_rw':True}))
"""
                output = call('filesystem-' + node + '-' + cname,
                              ['exec', '-i', name, '-c', cname, '--', 'python3', '-'],
                              ('TOKEN=' + repr(token) + '\n' + code).encode())
                require(json.loads(output.stdout)['shared_directory_rw'], 'FILESYSTEM_PROBE_FAILED')
            pod_ip = str(ipaddress.ip_address(status['podIP']))
            sandbox = next(c for c in manifest['spec']['containers'] if c['name'] == 'sandbox')
            ports = [p['containerPort'] for p in sandbox.get('ports', []) if p.get('name') == 'http']
            require(len(ports) == 1, 'SANDBOX_HTTP_PORT_AMBIGUOUS')
            code = """import urllib.request,json,os
from agent_sandbox import Sandbox
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for port,path in ((PORT,'/v1/sandbox'),(8788,'/health')):
 req=urllib.request.Request('http://'+IP+':'+str(port)+path,headers={'Authorization':'Bearer '+KEY})
 with opener.open(req,timeout=10) as response: assert response.status==200
for name in ('no_proxy', 'NO_PROXY'):
 os.environ[name] = IP
client = Sandbox(base_url='http://'+IP+':'+str(PORT), headers={'Authorization':'Bearer '+KEY}, timeout=20)
reply = client.shell.exec_command(command="printf '%s' "+MARK+" > /mnt/user-data/outputs/.accept-command && cat /mnt/user-data/outputs/.accept-command", no_change_timeout=15)
assert reply.data and MARK in (reply.data.output or '')
print(json.dumps({'sandbox_api':200,'ppt_host_health':200,'command_api':True}))
"""
            marker = secrets.token_hex(16)
            output = call('gateway-health-' + node, ['exec', '-i', gateway, '-c', 'gateway', '--', '/app/backend/.venv/bin/python', '-'],
                          ('IP=' + repr(pod_ip) + '\nPORT=' + repr(ports[0]) + '\nKEY=' + repr(api_key) + '\nMARK=' + repr(marker) + '\n' + code).encode(),
                          timeout=60)
            health = json.loads(output.stdout)
            observed = call('confirm-command-' + node, ['exec', name, '-c', 'ppt-master-agent-host', '--',
                            'cat', '/mnt/user-data/outputs/.accept-command']).stdout
            require(observed == marker.encode(), 'COMMAND_OUTPUT_NOT_SHARED')
            result['nodes'].append(dict(node=node, pod=name, passed=True, health=health,
                                        dns=True, shared_directory_rw_both_containers=True,
                                        runtime_image_ids={n: s['imageID'] for n, s in statuses.items()}))
            emit('NODE_STARTUP_PASS', node=node, health=health)
            delete(name)
            created.remove(name)
        result['passed'] = True
    except Exception as exc:
        result.update(error_class=type(exc).__name__, error=str(exc))
        for name in created:
            try:
                pod = get(['pod', name])
                (record / (name + '.status.json')).write_text(json.dumps(pod.get('status', {}), indent=2))
                for cname in ('prepare-qa-data', 'sandbox', 'ppt-master-agent-host'):
                    p = call('logs', ['logs', name, '-c', cname, '--tail=60'], check=False)
                    (record / (name + '-' + cname + '.PRIVATE.log')).write_bytes(p.stdout)
            except Exception:
                pass
    finally:
        for name in list(created):
            try:
                delete(name)
                created.remove(name)
            except Exception as exc:
                result.setdefault('cleanup_errors', []).append(str(exc))
        if prefixes and not created:
            cleanup_name = 'sandbox-qa-clean-' + token[:10]
            code = """from pathlib import Path
import shutil
base=Path('/mnt/qa-home')
for prefix in PREFIXES:
 root=base/prefix
 assert root.parent==base and root.name.startswith('.node-acceptance-'+TOKEN+'-')
 assert not root.is_symlink()
 if not root.exists(): continue
 assert (root/'.qa-owner').read_text()==TOKEN
 shutil.rmtree(root)
print('QA_DIRECTORIES_REMOVED')
"""
            cleanup = {'apiVersion': 'v1', 'kind': 'Pod',
                'metadata': {'name': cleanup_name, 'namespace': NAMESPACE,
                             'labels': {'app': 'sandbox-node-acceptance', 'qa-token': token}},
                'spec': {'nodeName': next(iter(NODES)), 'restartPolicy': 'Never',
                         'activeDeadlineSeconds': 120, 'automountServiceAccountToken': False,
                         'containers': [{'name': 'cleanup', 'image': PRIMARY, 'imagePullPolicy': 'Never',
                            'command': ['python3', '-c', 'PREFIXES=' + repr(prefixes) + '\nTOKEN=' + repr(token) + '\n' + code],
                            'resources': {'requests': {'cpu': '10m', 'memory': '32Mi'}, 'limits': {'cpu': '100m', 'memory': '128Mi'}},
                            'securityContext': {'runAsUser': 0, 'allowPrivilegeEscalation': False},
                            'volumeMounts': [{'name': 'home', 'mountPath': '/mnt/qa-home'}]}],
                         'volumes': [{'name': 'home', 'persistentVolumeClaim': {'claimName': 'deer-flow-userdata-rwx-pvc'}}]}}
            try:
                create(cleanup)
                deadline = time.monotonic() + 150
                while True:
                    pod = get(['pod', cleanup_name])
                    phase = pod.get('status', {}).get('phase')
                    if phase == 'Succeeded':
                        result['qa_directories_removed'] = True
                        break
                    require(phase != 'Failed' and time.monotonic() < deadline, 'QA_DIRECTORY_CLEANUP_FAILED')
                    time.sleep(3)
            except Exception as exc:
                result.setdefault('cleanup_errors', []).append(str(exc))
            finally:
                try:
                    delete(cleanup_name)
                except Exception as exc:
                    result.setdefault('cleanup_errors', []).append(str(exc))
        if result.get('cleanup_errors'):
            result['passed'] = False
        result['qa_prefixes'] = prefixes
        result['result'] = 'SANDBOX_NODE_STARTUP_ACCEPTED_NOT_ENABLED' if result['passed'] else 'SANDBOX_NODE_STARTUP_NOT_ACCEPTED'
        result['scope'] = 'Real image startup, synthetic API key, isolated NFS QA roots, DNS and Gateway-to-Pod health; no model/PPT generation task'
        (record / 'RESULT.json').write_text(json.dumps(result, indent=2) + '\n')
        emit('RESULT', **result)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
