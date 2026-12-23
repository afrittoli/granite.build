#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""Draw the talk's recordings from the event logs that ``talk.py`` wrote.

    python render.py OUT_DIR [demo ...]

Writes ``<demo>.mp4`` and ``<demo>.png`` (the last picture) for each demo.
Commands, outputs, scores and states come from ``events.jsonl``.  Only the
captions and the order of the pictures are written here.  Needs Google Chrome
(or ``CHROME``) and the ``imageio-ffmpeg`` package.
"""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import imageio_ffmpeg

STATE = Path(__file__).resolve().parent.parent / ".state" / "talk"
CHROME = os.environ.get(
    "CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)
NOISE = re.compile(r"^(\s*$|\s*\[[-#]+\]|\(\d/\d\)|🏁|✅)")
# The help that "gb build start" prints after the build's address.
HELP = re.compile(r"^(To get the |By default this gives|build\. To get|\s*gb build )")
STYLE = """
*{box-sizing:border-box;margin:0}body{width:1920px;font-family:'IBM Plex Sans',Arial,sans-serif}
section{width:1920px;height:1080px;background:#F8F6F0;color:#111C2E;padding:56px 72px;
display:flex;flex-direction:column;gap:30px;overflow:hidden}
h1{font-size:46px}.main{flex:1;display:flex;gap:36px;min-height:0}
.term{flex:1.35;background:#0F1929;color:#C9D6E8;border-radius:14px;padding:32px;display:flex;
flex-direction:column;justify-content:flex-end;overflow:hidden;
font:25px/1.42 'JetBrains Mono',Menlo,monospace}
.term div{white-space:pre-wrap;overflow-wrap:anywhere}.cmd{color:#FFF;font-weight:600;margin-top:18px}
.key{color:#F2B45A;font-weight:600}.side{flex:1;display:flex;flex-direction:column;gap:24px}
.card{background:#FFFEFB;border:2px solid #BBC6D3;border-radius:14px;padding:20px 28px;font-size:29px;
line-height:1.35}.card b{display:block;font-size:25px;color:#45536A;font-weight:600}
.card.good{border-color:#1B57C4;background:#DCE7FB}.card.bad{border-color:#B0420C;background:#FBE5D8}
.score{font-size:76px;font-weight:700;line-height:1;float:left;margin-right:28px}.mono{white-space:pre-wrap;overflow-wrap:anywhere;
font:26px/1.45 'JetBrains Mono',Menlo,monospace}
.rec{padding-top:26px}.cap{font-size:40px;font-weight:600;min-height:56px}.foot{font-size:20px;color:#45536A}
"""


def clean(output: str) -> list:
    """The lines a viewer needs, with long hashes and ids shortened."""
    lines = [x.rstrip() for x in output.splitlines() if not NOISE.match(x)]
    if any(x.startswith("To get the build status") for x in lines):
        lines = [x for x in lines if not HELP.match(x)] or ["submitted"]
    short = []
    for line in lines:
        line = re.sub(r"\b([0-9a-f]{8})[0-9a-f]{32,}\b", r"\1", line)
        line = re.sub(r"\b([0-9a-f]{8})(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", r"\1", line)
        short.append(line)
    return short


class Film:
    """The pictures of one demo, and the state they show."""

    def __init__(self, demo: str) -> None:
        self.demo = demo
        text = (STATE / demo / "events.jsonl").read_text(encoding="utf-8")
        self.events = [json.loads(line) for line in text.splitlines()]
        self.commit = self.events[0]["commit"][:8]
        self.title = ""
        self.lines, self.cards, self.frames = [], {}, []

    def find(self, kind: str, nth: int = 0, **match) -> dict:
        """The nth event of a kind; ``match`` values are substrings."""
        found = [
            e
            for e in self.events
            if e["kind"] == kind and all(v in str(e.get(k)) for k, v in match.items())
        ]
        return found[nth]

    def run(self, starts: str, nth: int = 0, key: str = "", keep: int = 9) -> None:
        """Show a command and its output; mark the lines that match ``key``."""
        event = self.find("command", nth, command=starts)
        self.lines.append(("cmd", "$ " + event["command"]))
        for line in clean(event["output"])[:keep]:
            marked = bool(key) and re.search(key, line) is not None
            self.lines.append(("key" if marked else "", line))

    def card(self, name: str, title: str, body: str, look: str = "") -> None:
        self.cards[name] = (
            f'<div class="card {look}"><b>{html.escape(title)}</b>{body}</div>'
        )

    def mono(self, name: str, title: str, text: str, look: str = "") -> None:
        self.card(name, title, f'<div class="mono">{html.escape(text)}</div>', look)

    def score(self, name: str, build: dict, look: str) -> None:
        line = build["lineage"]
        record = (
            f"{line['channel']} {line['version']}" + (" (locked)" * line["locked"])
            if line
            else "no version recorded"
        )
        body = f'<div class="score">{build["score"]:.2f}</div><div class="rec">{html.escape(record)}</div>'
        self.card(name, f"{build['label']} · {build['file']}", body, look)

    def versions(self, nth: int) -> None:
        """The admission state of every version, from the nth status."""
        states = [e["admission"] for e in self.events if "admission" in e][nth]
        bad = any(state in ("held", "withdrawn") for state in states.values())
        text = "\n".join(f"{v}  {state}" for v, state in states.items())
        self.mono("versions", "On this server", text, "bad" if bad else "")

    def cut(self, seconds: float, caption: str) -> None:
        """One picture of the state so far."""
        term = "".join(
            f'<div class="{look}">{html.escape(line)}</div>'
            for look, line in self.lines[-18:]
        )
        self.frames.append(
            (
                seconds,
                f"<section><h1>{html.escape(self.title)}</h1>"
                f'<div class="main"><div class="term">{term}</div>'
                f'<div class="side">{"".join(self.cards.values())}</div></div>'
                f'<div class="cap">{html.escape(caption)}</div>'
                f'<div class="foot">DRAFT. Drawn from a real run at {self.commit}. '
                "Waiting times are cut.</div></section>",
            )
        )


def share(f: Film) -> None:
    f.title = "A step goes from one team to another"
    f.mono("step", "Acme's step repository", "eval/toy-accuracy")
    f.cut(4, "The Acme team owns this step, in its own repository.")
    f.run("gb step release")
    f.cut(6, "Acme releases version 1.0.0. The release record is signed.")
    f.run("gb channel sign")
    f.mono("offer", "Acme's channel offers", "eval/toy-accuracy 1.0.0")
    f.cut(5, "Acme lists the version in its channel.")
    f.run("gb channel refresh")
    f.versions(0)
    f.cut(
        6, "The system admin has accepted the channel. A refresh verifies and admits."
    )
    f.mono("space", "The other team's space.yaml", f.find("file", name="space")["text"])
    f.run("gb space channels update")
    f.cut(6, "Another team subscribes its space.")
    f.cards.pop("step")
    f.mono("use", "Their build", f.find("file", name="their-eval")["text"])
    f.run("gb build start")
    f.cut(5, "Its build names the step by channel, name and major version.")
    f.score("score", f.find("build"), "good")
    f.cut(6, "No pull request to granite.build, and no copy of the step.")


def today(f: Film) -> None:
    f.title = "Today: one build file, run twice"
    f.mono("file", "nightly.yaml", f.find("file")["text"])
    f.cut(4, "One build file. It names a step.")
    f.run("gb build start")
    f.score("one", f.find("build", 0), "good")
    f.cut(6, "The first run scores 0.63.")
    f.mono("diff", "Another team's repository", f.find("diff")["text"], "bad")
    f.cut(6, "Another team merges a change to the step's default.")
    f.run("gb build start", 1)
    f.score("two", f.find("build", 1), "bad")
    f.cut(8, "The same file scores 0.39. The build record does not say what changed.")


def _two(f: Film) -> None:
    f.versions(0)
    f.run("gb recipe lock locked-eval")
    f.cut(5, "Version 1.0.0 is admitted. A recipe locks it.")
    f.mono("diff", "The step's author changes a default", f.find("diff")["text"])
    f.run("gb step release", 1)
    f.cut(6, "The changed default is released as 1.0.1.")
    f.run("gb channel sign", 1)
    f.run("gb channel refresh", 1)
    f.run("gb space channels update", 1)
    f.versions(1)
    f.cut(6, "The channel offers 1.0.1, the server admits it, the space takes it.")


def same_change(f: Film) -> None:
    f.title = "With channels: the same change, as a version"
    _two(f)
    f.cards.pop("diff")
    f.run("gb build start", 0)
    f.score("locked", f.find("build", 0), "good")
    f.cut(6, "The locked recipe still runs 1.0.0.")
    f.run("gb build start", 1)
    f.score("open", f.find("build", 1), "bad")
    f.cut(8, "The build that names @1 takes 1.0.1. Each record says which version ran.")


def edited(f: Film) -> None:
    f.title = "A release edited after it was signed"
    f.run("gb channel status")
    f.versions(0)
    f.cut(5, "Version 1.0.0 is admitted.")
    edit = f.find("edit")
    f.mono(
        "edit",
        "eval/toy-accuracy/1.0.0.json",
        f"- commit: {edit['was'][:12]}\n+ commit: {edit['now'][:12]}",
        "bad",
    )
    f.cut(6, "Someone with write access points 1.0.0 at other code.")
    f.run("gb channel refresh", 1, key="held eval")
    f.run("gb channel status", 1, key="held")
    f.versions(1)
    f.cut(
        8,
        "The signature no longer matches. The version is held and builds cannot use it.",
    )


def withdraw(f: Film) -> None:
    f.title = "One command stops a version"
    f.run("gb channel status", 1)
    f.versions(1)
    f.score("nightly", f.find("build", 0), "")
    f.score("candidate", f.find("build", 1), "")
    f.cut(5, "Two builds ran 1.0.1. Its new default turns out to be wrong.")
    f.run("gb channel withdraw", key="release-candidate|nightly")
    f.versions(2)
    f.cut(8, "The system admin withdraws it, and sees which builds used it.")
    f.run("gb build validate", key="withdrawn")
    f.cut(7, "A recipe locked to 1.0.1 is refused, with the reason.")
    f.cards.pop("candidate")
    f.run("gb build start -f nightly", 1)
    f.score("again", f.find("build", 2), "good")
    f.cut(7, "The build that names @1 falls back to 1.0.0, with no edit.")


FILMS = {
    "today": today,
    "share": share,
    "same-change": same_change,
    "edited": edited,
    "withdraw": withdraw,
}


def render(demo: str, out: Path) -> None:
    film = Film(demo)
    FILMS[demo](film)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as name:
        tmp = Path(name)
        listing = []
        for i, (seconds, body) in enumerate(film.frames):
            page = tmp / f"{i:02}.html"
            page.write_text(
                f'<meta charset="utf-8"><style>{STYLE}</style>{body}', encoding="utf-8"
            )
            subprocess.run(
                [
                    CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    f"--user-data-dir={tmp / 'profile'}", "--window-size=1920,1080",
                    f"--screenshot={tmp / f'{i:02}.png'}", page.as_uri(),
                ],
                check=True, capture_output=True,
            )  # fmt: skip
            listing += [f"file '{i:02}.png'", f"duration {seconds}"]
        last = f"{len(film.frames) - 1:02}.png"
        (tmp / "list.txt").write_text("\n".join([*listing, f"file '{last}'"]))
        subprocess.run(
            [
                ffmpeg, "-loglevel", "error", "-y", "-f", "concat",
                "-i", str(tmp / "list.txt"), "-vf", "fps=10,format=yuv420p",
                "-c:v", "libx264", "-crf", "20", str(out / f"{demo}.mp4"),
            ],
            check=True,
        )  # fmt: skip
        shutil.copy(tmp / last, out / f"{demo}.png")
        frames = out / "frames" / demo
        shutil.rmtree(frames, ignore_errors=True)
        frames.mkdir(parents=True)
        for picture in sorted(tmp.glob("[0-9][0-9].png")):
            shutil.copy(picture, frames)
    print(f"{demo}: {sum(s for s, _ in film.frames)} s, {len(film.frames)} pictures")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    for chosen in sys.argv[2:] or FILMS:
        render(chosen, target)
