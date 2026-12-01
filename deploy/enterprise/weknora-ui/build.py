"""Apply the enterprise KB upload policy to a prepared WeKnora frontend and build it."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent


def prepare(frontend):
    if not (frontend / 'src/views/knowledge/KnowledgeBase.vue').is_file():
        raise SystemExit('Pass the WeKnora frontend directory containing src/views/knowledge/KnowledgeBase.vue')
    # Treat frontend/ as the patch root, even inside a larger Git checkout.
    env = {**os.environ, 'GIT_CEILING_DIRECTORIES': str(frontend.parent)}
    command = ['git', 'apply']
    patch = str(HERE / 'upload-limit.patch')
    already = subprocess.run(command + ['--reverse', '--check', patch], cwd=frontend,
                             env=env, capture_output=True)
    if already.returncode:
        subprocess.run(command + ['--check', patch], cwd=frontend, env=env, check=True)
        subprocess.run(command + [patch], cwd=frontend, env=env, check=True)
    if not (frontend / 'src/views/knowledge/utils/useKnowledgeUploadLimit.ts').is_file():
        raise SystemExit('The frontend upload policy is missing after patching')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('frontend', type=Path)
    args = parser.parse_args()
    frontend = args.frontend.resolve()
    prepare(frontend)
    npm = shutil.which('npm.cmd' if os.name == 'nt' else 'npm')
    if not npm:
        raise SystemExit('npm is required to build the WeKnora web assets')
    subprocess.run([npm, 'run', 'build'], cwd=frontend, check=True)
    subprocess.run(['node', str(HERE / 'check-upload.cjs'), str(frontend / 'dist')], check=True)


if __name__ == '__main__':
    main()
