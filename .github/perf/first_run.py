"""Temporary: time check-all --deep on Windows for released and branch code,
on the first run after an upgrade (kept parses no longer match) and on the
run after it. Prints the --timings lines of every run."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
WORK = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "perf"
PROJECT = WORK / "project"
KEEP = ("breaking ·", "Timings:", "reading your", "finding versions", "release notes", "deep:",
        "matching", "network:", "cache:", "PROBE", "Error", "Traceback")


def make_project():
    PROJECT.mkdir(parents=True)
    shutil.copy(HERE / "requirements.txt", PROJECT / "requirements.txt")
    (PROJECT / "models").mkdir()
    for i in range(20):
        (PROJECT / "models" / f"thing{i}.py").write_text(
            "from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, func, select\n"
            "from sqlalchemy.orm import Session, declarative_base, relationship\n\n"
            "Base = declarative_base()\n\n\n"
            f"class Thing{i}(Base):\n"
            f"    __tablename__ = 'thing{i}'\n"
            "    id = Column(Integer, primary_key=True)\n"
            "    name = Column(String(100), nullable=False)\n"
            "    body = Column(Text)\n"
            "    active = Column(Boolean, default=True)\n"
            "    created = Column(DateTime, server_default=func.now())\n"
            "    owner_id = Column(Integer, ForeignKey('owner.id'))\n"
            "    owner = relationship('Owner', back_populates='things')\n\n\n"
            f"def get_thing{i}(db: Session, thing_id: int):\n"
            f"    return db.execute(select(Thing{i}).where(Thing{i}.id == thing_id)).scalar_one_or_none()\n\n\n"
            f"def count_thing{i}(db: Session):\n"
            f"    return db.query(func.count(Thing{i}.id)).scalar()\n")
    (PROJECT / "routers").mkdir()
    for i in range(15):
        (PROJECT / "routers" / f"route{i}.py").write_text(
            "from fastapi import APIRouter, Depends, HTTPException, status\n"
            "from pydantic import BaseModel, Field\n"
            "from starlette.requests import Request\n\n"
            "router = APIRouter()\n\n\n"
            f"class Item{i}(BaseModel):\n"
            "    name: str = Field(min_length=1)\n"
            "    size: int = 0\n\n\n"
            f"@router.get('/items{i}/{{item_id}}', status_code=status.HTTP_200_OK)\n"
            f"async def read{i}(item_id: int, request: Request):\n"
            "    if item_id < 0:\n"
            "        raise HTTPException(status_code=404, detail='missing')\n"
            f"    return Item{i}(name=str(item_id)).model_dump()\n")
    (PROJECT / "config.py").write_text(
        "from pydantic_settings import BaseSettings, SettingsConfigDict\n\n\n"
        "class Settings(BaseSettings):\n"
        "    model_config = SettingsConfigDict(env_file='.env')\n"
        "    secret: str = 'x'\n")
    (PROJECT / "auth.py").write_text(
        "import bcrypt\nimport jwt\n\n\n"
        "def hash_password(p: str) -> bytes:\n    return bcrypt.hashpw(p.encode(), bcrypt.gensalt())\n\n\n"
        "def check(p: str, h: bytes) -> bool:\n    return bcrypt.checkpw(p.encode(), h)\n\n\n"
        "def token(sub: str, key: str) -> str:\n    return jwt.encode({'sub': sub}, key, algorithm='HS256')\n\n\n"
        "def read(t: str, key: str) -> dict:\n    return jwt.decode(t, key, algorithms=['HS256'])\n")
    (PROJECT / "client.py").write_text(
        "import httpx\n\n\n"
        "async def fetch(url: str) -> str:\n"
        "    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:\n"
        "        r = await client.get(url)\n        r.raise_for_status()\n        return r.text\n")
    (PROJECT / "migrations").mkdir()
    (PROJECT / "migrations" / "env.py").write_text(
        "from alembic import context, op\nimport sqlalchemy as sa\n\n\n"
        "def upgrade():\n    op.add_column('thing0', sa.Column('extra', sa.String(10)))\n\n\n"
        "def run():\n    context.configure(url='sqlite://')\n")
    (PROJECT / "tests").mkdir()
    (PROJECT / "tests" / "test_things.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef n():\n    return 1\n\n\n"
        "@pytest.mark.parametrize('x', [1, 2])\ndef test_x(n, x):\n    assert n + x > 0\n")


def install(version):
    target = WORK / f"v{version}"
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--only-binary=:all:",
                    "--target", str(target), f"pyupcheck=={version}"], check=True)
    return target


def run(label, code, cache, *extra, probe=False, hires=False):
    env = dict(os.environ, PYUPCHECK_CACHE_DIR=str(cache), PYUPCHECK_NO_GH_AUTH="1", COLUMNS="120",
               PYTHONIOENCODING="utf-8")
    if hires:
        env["HIRES"] = "1"
    for k in ("GITHUB_TOKEN", "GH_TOKEN"):
        env.pop(k, None)
    if probe:
        env["PROBE"] = "1"
    t = time.perf_counter()
    p = subprocess.run([sys.executable, str(HERE / "boot.py"), str(code), "check-all", "--deep", "--timings",
                        *extra], cwd=PROJECT, env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    wall = time.perf_counter() - t
    print(f"--- {label}: {wall:.1f} s (exit {p.returncode})")
    for line in (p.stdout + p.stderr).splitlines():
        if any(k in line for k in KEEP):
            print("   ", line.strip())
    sys.stdout.flush()
    return wall


def upgraded(code):
    """An upgrade that changes the parser: no kept parse matches."""
    with open(Path(code) / "depshift" / "release_notes.py", "a", encoding="utf-8") as f:
        f.write(f"\n# {time.time()}\n")


def bumped(code):
    """An upgrade that leaves the parser alone: only the version changes."""
    f = Path(code) / "depshift" / "__init__.py"
    f.write_text(re.sub(r'__version__ = "([^"]+)"', r'__version__ = "\1.post1"', f.read_text(encoding="utf-8")),
                 encoding="utf-8")


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    make_project()
    codes = {"0.29.0": install("0.29.0"), "0.29.1": install("0.29.1"), "branch": ROOT}
    base = WORK / "cache-base"
    run("0.29.0 cold (fills the cache)", codes["0.29.0"], base)
    run("0.29.0 warm", codes["0.29.0"], base)
    summary = []
    subprocess.run([sys.executable, str(HERE / "gil_handoff.py")], check=False)
    variants = [(name, code, False) for name, code in codes.items()] + [("branch+1ms", ROOT, True)]
    for rep in (1, 2):
        for name, code, hires in variants:
            cache = WORK / f"cache-{name}-{rep}"
            shutil.rmtree(cache, ignore_errors=True)
            shutil.copytree(base, cache)
            upgraded(code)
            first = run(f"{name} first run after an upgrade (#{rep})", code, cache, probe=rep == 2, hires=hires)
            again = run(f"{name} the run after (#{rep})", code, cache, probe=rep == 2, hires=hires)
            summary.append((name, rep, first, again))
    bumped(ROOT)
    run("branch after an upgrade that leaves the parser alone", ROOT, WORK / "cache-branch-2")
    for name in ("0.29.1", "branch"):
        cache = WORK / f"cache-{name}-j1"
        shutil.copytree(base, cache)
        upgraded(codes[name])
        run(f"{name} first run after an upgrade, -j 1", codes[name], cache, "-j", "1")
    print("\nSUMMARY (seconds): version, repeat, first run after an upgrade, the run after")
    for name, rep, first, again in summary:
        print(f"  {name:10} #{rep}  {first:6.1f}  {again:6.1f}")


if __name__ == "__main__":
    main()
