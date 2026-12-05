"""机械化的仓库约定检查，取代 AGENTS/docs 中的对应 prose。

这里的常量就是约定的唯一权威版本；文档只保留指针。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# .scratch issue 的 Status 允许值：五个 triage 标签 + 生命周期状态。
ALLOWED_STATUS = {
    "needs-triage",
    "needs-info",
    "ready-for-agent",
    "ready-for-human",
    "wontfix",
    "proposed",
    "in-progress",
    "done",
}

# 底层包不得依赖 host/UI 包。
LOWER_PACKAGES = ["knuth-core", "knuth-llmd", "knuth-toold", "knuth-runtime"]
FORBIDDEN_IMPORTS = re.compile(r"^\s*(?:from|import)\s+knuth_(cli|agui|im)\b", re.M)

CJK = re.compile(r"[一-鿿]")


def _md_files(*dirs: str) -> list[Path]:
    out: list[Path] = []
    for d in dirs:
        p = ROOT / d
        if p.is_file():
            out.append(p)
        elif p.is_dir():
            out.extend(p.rglob("*.md"))
    return out


class DocsLintTest(unittest.TestCase):
    def test_lower_packages_do_not_import_hosts(self) -> None:
        for pkg in LOWER_PACKAGES:
            for py in (ROOT / "packages" / pkg / "src").rglob("*.py"):
                m = FORBIDDEN_IMPORTS.search(py.read_text(encoding="utf-8"))
                self.assertIsNone(m, f"{py.relative_to(ROOT)} 依赖了 host 包: {m and m.group(0)!r}")

    def test_scratch_issue_layout_and_status(self) -> None:
        name_re = re.compile(r"^\d{2}-[a-z0-9-]+\.md$")
        for issue in (ROOT / ".scratch").glob("*/issues/*.md"):
            rel = issue.relative_to(ROOT)
            self.assertRegex(issue.name, name_re, f"{rel}: issue 文件名必须是 NN-slug.md")
            text = issue.read_text(encoding="utf-8")
            m = re.search(r"^Status:\s*(\S+)", text, re.M)
            self.assertIsNotNone(m, f"{rel}: 缺少 'Status:' 行")
            assert m is not None
            self.assertIn(m.group(1), ALLOWED_STATUS, f"{rel}: 非法 Status {m.group(1)!r}")

    def test_docs_are_written_in_chinese(self) -> None:
        for md in _md_files("AGENTS.md", "docs"):
            self.assertRegex(
                md.read_text(encoding="utf-8"),
                CJK,
                f"{md.relative_to(ROOT)}: 文档必须用中文编写",
            )

    def test_adr_index_matches_files(self) -> None:
        adr_dir = ROOT / "docs" / "decisions"
        index = (adr_dir / "README.md").read_text(encoding="utf-8")
        indexed = dict(re.findall(r"^\|\s*(ADR-\d+)\s*\|\s*(\w+)\s*\|", index, re.M))
        on_disk: dict[str, str] = {}
        for f in adr_dir.glob("ADR-*.md"):
            adr_id = f.name.split("-", 2)[0] + "-" + f.name.split("-", 2)[1]
            m = re.search(r"^##\s*状态\s*\n+(\w+)", f.read_text(encoding="utf-8"), re.M)
            self.assertIsNotNone(m, f"{f.name}: 缺少 '## 状态' 小节")
            assert m is not None
            on_disk[adr_id] = m.group(1)
        self.assertEqual(set(indexed), set(on_disk), "ADR 索引与磁盘文件不一致")
        for adr_id, status in on_disk.items():
            self.assertEqual(indexed[adr_id], status, f"{adr_id}: 索引状态与文件状态不一致")

    def test_relative_md_links_resolve(self) -> None:
        """活文档里的相对链接必须指向存在的文件;冻结的 ADR 正文豁免。"""
        link = re.compile(r"\]\((?!https?://|#)([^)#]+)(?:#[^)]*)?\)")
        live = [ROOT / "AGENTS.md", ROOT / "README.md", ROOT / "docs" / "decisions" / "README.md"]
        live += [p for p in (ROOT / "docs").rglob("*.md")
                 if not p.name.startswith("ADR-")]
        for md in live:
            if not md.is_file():
                continue
            for target in link.findall(md.read_text(encoding="utf-8")):
                resolved = (md.parent / target).resolve()
                self.assertTrue(
                    resolved.exists(),
                    f"{md.relative_to(ROOT)}: 死链 {target!r}",
                )

    def test_documented_env_vars_exist_in_code(self) -> None:
        documented: set[str] = set()
        for md in _md_files("AGENTS.md", "docs"):
            documented.update(re.findall(r"KNUTH_[A-Z_]+", md.read_text(encoding="utf-8")))
        in_code: set[str] = set()
        for py in (ROOT / "packages").rglob("src/**/*.py"):
            in_code.update(re.findall(r"KNUTH_[A-Z_]+", py.read_text(encoding="utf-8")))
        self.assertLessEqual(documented, in_code, f"文档提到的 env var 不在代码中: {documented - in_code}")


if __name__ == "__main__":
    unittest.main()
