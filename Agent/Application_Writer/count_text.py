import argparse
import sys
from pathlib import Path


def measure(text, unit="characters", whitespace="include", encoding="utf-8"):
    if whitespace == "exclude":
        text = "".join(character for character in text if not character.isspace())
    elif whitespace == "exclude-spaces":
        text = text.replace(" ", "")
    return len(text.encode(encoding)) if unit == "bytes" else len(text)


def main():
    parser = argparse.ArgumentParser(description="지원서 제출 본문의 글자 수 또는 바이트 수를 계산합니다.")
    parser.add_argument("path", nargs="?", help="UTF-8 본문 파일. 생략 시 UTF-8 표준 입력.")
    parser.add_argument("--unit", choices=("characters", "bytes"), default="characters")
    parser.add_argument("--whitespace", choices=("include", "exclude", "exclude-spaces"), default="include")
    parser.add_argument("--encoding", default="utf-8", help="바이트 계산에 사용할 인코딩")
    args = parser.parse_args()
    raw = Path(args.path).read_bytes() if args.path else sys.stdin.buffer.read()
    print(measure(raw.decode("utf-8"), args.unit, args.whitespace, args.encoding))


if __name__ == "__main__":
    main()
