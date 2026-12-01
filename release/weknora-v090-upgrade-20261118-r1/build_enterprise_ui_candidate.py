"""Build a local-only ARM64 UI overlay on the downloaded official pinned image."""
import datetime
import hashlib
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
DOCKER = shutil.which('docker') or 'docker'
BASE = 'wechatopenai/weknora-ui@sha256:49444b200cce83dd7cbd26d9f3d4471fd6d3f5379c2a5b0da23875c33a66579d'
front = ROOT/'candidate/frontend'
release_build = ROOT.parents[1] / 'deploy/enterprise/weknora-ui/build.py'
subprocess.run([sys.executable, str(release_build), str(front)], check=True)
dist = front/'dist'
assert (dist/'index.html').is_file() and (dist/'embed.html').is_file()
html = (dist/'index.html').read_text(encoding='utf-8')
entries = re.findall(r'<script\b[^>]*type="module"[^>]*src="(/assets/[^"<>]+\.js)"', html)
assert len(entries) == 1, 'expected one compiled module entry'
entry = dist / entries[0].lstrip('/')
entry_text = entry.read_text(encoding='utf-8')
# Vite names this chunk main; prove the bootstrap is present instead of relying on its source filename.
assert 'enterprise-connection-state' in entry_text and 'deerflowWeknoraUi' in entry_text
assert 'enterpriseSession-' in entry_text
files = {str(p.relative_to(dist)).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest()
         for p in sorted(dist.rglob('*')) if p.is_file()}
assert not any(p.is_symlink() for p in dist.rglob('*'))
assert not any(k.endswith('.map') for k in files)
asset_sha = hashlib.sha256(json.dumps(files,sort_keys=True,separators=(',',':')).encode()).hexdigest()
source_files = ['index.html', 'src/enterprise-entry.ts', 'src/assets/enterprise.css',
                'src/utils/enterpriseSession.ts', 'src/stores/menu.ts', 'src/stores/ui.ts',
                'src/router/index.ts', 'src/views/platform/index.vue', 'src/components/UserMenu.vue',
                'src/views/knowledge/KnowledgeBaseEditorModal.vue', 'src/api/auth/index.ts',
                'src/components/doc-content.vue', 'src/utils/enterpriseKnowledgePermissions.ts',
                'src/views/knowledge/KnowledgeBase.vue', 'src/views/knowledge/components/KbUploadSourceDropdown.vue',
                'src/views/knowledge/components/UploadConfirmDialog.vue', 'src/views/knowledge/utils/useKnowledgeUploadLimit.ts']
source_sha = {name:hashlib.sha256((front/name).read_bytes()).hexdigest() for name in source_files}
context = ROOT/('ui-image-context-'+asset_sha[:12])
if not context.exists():
    context.mkdir()
    shutil.copytree(dist,context/'dist')
else:
    present = {str(p.relative_to(context/'dist')).replace('\\','/'):hashlib.sha256(p.read_bytes()).hexdigest()
               for p in (context/'dist').rglob('*') if p.is_file()}
    assert present==files,'existing context differs; refusing overwrite'
dockerfile = '\n'.join([
    'FROM '+BASE,
    'LABEL org.opencontainers.image.version="0.9.0-enterprise-candidate"',
    'LABEL org.opencontainers.image.revision="f17ee8a8da901bd658a4cb25f40b5fd41adbfdd7"',
    'LABEL com.cnooc.weknora.ui-assets-sha256="'+asset_sha+'"',
    '# Only the verified fixed web root inside this local build layer is replaced.',
    'RUN test "$(readlink -f /usr/share/nginx/html)" = /usr/share/nginx/html && rm -rf /usr/share/nginx/html && mkdir -p /usr/share/nginx/html',
    'COPY --chown=0:0 dist/ /usr/share/nginx/html/',
    ''
])
(context/'Dockerfile').write_text(dockerfile,encoding='utf-8',newline='\n')
tag='deerflow.local/weknora-ui:20261118-v090-enterprise-'+asset_sha[:12]
basecmd=[DOCKER,'--context','desktop-linux']
meta=json.loads(subprocess.check_output(basecmd+['image','inspect',BASE]))[0]
assert meta['Architecture']=='arm64'
log=ROOT/('UI-CANDIDATE-BUILD-'+asset_sha[:12]+'.log')
started=datetime.datetime.now(datetime.timezone.utc).isoformat()
with log.open('wb') as output:
    result=subprocess.run(basecmd+['build','--platform','linux/arm64','--network','none','--pull=false',
                                  '--progress=plain','--tag',tag,str(context)],stdout=output,stderr=subprocess.STDOUT,timeout=900)
report={'schema':'weknora-enterprise-ui-candidate-build.v1','started_at':started,
        'finished_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'base_image':BASE,'tag':tag,'exit_code':result.returncode,'assets_sha256':asset_sha,
        'asset_files':files,'enterprise_source_sha256':source_sha,'build_log':str(log),
        'local_only':True,'production_deployed':False,'target_arm64_64kib_host_qualified':False,
        'ordinary_upload_count_limit_proven':True,'complete_upgrade_qualified':False,
        'official_nginx_entrypoint_and_templates_preserved':True,
        'production_runtime_requires_max_file_size_mb':100}
if result.returncode==0:
    built=json.loads(subprocess.check_output(basecmd+['image','inspect',tag]))[0]
    assert built['Architecture']=='arm64'
    report.update(image_id=built['Id'],architecture=built['Architecture'])
(ROOT/'UI-CANDIDATE-BUILD.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print(json.dumps({k:v for k,v in report.items() if k not in ('asset_files','enterprise_source_sha256')},ensure_ascii=False))
raise SystemExit(result.returncode)
