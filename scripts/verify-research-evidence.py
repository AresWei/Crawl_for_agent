"""Check one evidence ZIP offline. No extraction, source lookup or network."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from research_crawler.exports.evidence_package import EvidencePackageError, MAX_PACKAGE_BYTES, verify_package


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    args = parser.parse_args()
    try:
        if not args.package.is_file():
            raise OSError
        with args.package.open('rb') as stream:
            result = verify_package(stream.read(MAX_PACKAGE_BYTES+1))
    except (OSError, EvidencePackageError):
        print('离线校验未通过：无法读取、包格式不正确或内容不一致。', file=sys.stderr)
        return 1
    print(f"包内数据一致：{len(result['claims'])} 条结论，{len(result['supports'])} 条引文。"
          "此校验不证明来源真实性或结论正确性。")
    return 0


if __name__ == '__main__':
    sys.exit(main())
