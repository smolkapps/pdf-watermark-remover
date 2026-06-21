"""Shared pytest fixtures: ensure the synthetic PDFs exist before tests run."""

from __future__ import annotations

import os

import pytest

import tests.make_fixtures as mf


def _ensure(path: str, builder) -> str:
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        builder(path)
    return path


@pytest.fixture(scope="session", autouse=True)
def _generate_fixtures():
    """Regenerate fixtures once per session so tests never rely on stale files."""
    os.makedirs(mf.FIXDIR, exist_ok=True)
    mf.make_text_diagonal(os.path.join(mf.FIXDIR, "text_diagonal.pdf"))
    mf.make_multipage_draft(os.path.join(mf.FIXDIR, "multipage_draft.pdf"))
    mf.make_annotation_wm(os.path.join(mf.FIXDIR, "annotation_wm.pdf"))
    yield


@pytest.fixture
def text_diagonal_pdf():
    return os.path.join(mf.FIXDIR, "text_diagonal.pdf")


@pytest.fixture
def multipage_draft_pdf():
    return os.path.join(mf.FIXDIR, "multipage_draft.pdf")


@pytest.fixture
def annotation_wm_pdf():
    return os.path.join(mf.FIXDIR, "annotation_wm.pdf")
