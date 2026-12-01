"""Fixed, bounded entry point; receives no application credentials or network config."""
import hashlib
import json
import os
from pathlib import Path
import resource
import sys


WHEELS = {
    'et_xmlfile-2.0.0-py3-none-any.whl': '7a91720bc756843502c3b7504c77b8fe44217c85c537d85037f0f536151b2caa',
    'openpyxl-3.1.5-py2.py3-none-any.whl': '5282c12b107bffeef825f4617dc029afaf41d0ea60823bbb665ef3079dc79de2',
    'xlrd-2.0.2-py2.py3-none-any.whl': 'ea762c3d29f4cca48d82df517b6d89fbce4db3107f9d78713e48cd321d5c9aa9',
}


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (90, 95))
    resource.setrlimit(resource.RLIMIT_FSIZE, (256 * 1024**2, 256 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    root = Path(__file__).resolve().parent
    for name, digest in WHEELS.items():
        wheel = root / 'wheelhouse' / name
        if wheel.is_symlink() or hashlib.sha256(wheel.read_bytes()).hexdigest() != digest:
            print(json.dumps({'status': 'FAILED', 'error_code': 'EXCEL_READER_DEPENDENCY_MISMATCH'}))
            return 1
        sys.path.insert(0, str(wheel))
    sys.path.insert(0, str(root))
    import table_reader
    return table_reader.main()


if __name__ == '__main__':
    sys.exit(main())
