import pathlib
import re
import sys


def main() -> None:
    src = pathlib.Path("ref/README.md").read_text()
    out = pathlib.Path("tasks")
    out.mkdir(parents=True, exist_ok=True)
    force = "--force" in sys.argv

    for match in re.finditer(r"#### #(P\d+) — (.+?)\n(.*?)(?=\n#### #|\Z)", src, re.S):
        pid, title, body = match.groups()
        touch = re.search(r"Touch: (.+)", body).group(1).strip()
        globs = [f"work/proteus/{p.strip().rstrip('/')}/*" for p in touch.split(",")]
        path = out / f"{pid.lower()}.md"
        if path.exists() and not force:
            continue
        path.write_text(
            f"---\nid: {pid.lower()}\ntitle: {title}\nexpects:\n"
            + "".join(f"  - {g}\n" for g in globs)
            + "accept: cd work/proteus && go build ./...\n---\n\n"
            + body
        )


if __name__ == "__main__":
    main()
