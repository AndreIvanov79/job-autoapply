import subprocess
import sys

from autoapply import i18n
from tests.conftest import ROOT


def test_catalog_is_complete():
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "i18n_check.py")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_translation_and_fallback():
    i18n.set_lang("ru")
    assert i18n.t("⏭ Skip") == "⏭ Пропустить"
    assert i18n.t("an unknown message {x}", x=1) == "an unknown message 1"
    assert i18n.lang_name() == "Russian"
    i18n.set_lang("xx")
    assert i18n.lang() == "en" and i18n.t("⏭ Skip") == "⏭ Skip"


def test_plugin_translations():
    i18n.add_translations("ru", {"plugin message": "сообщение плагина"})
    i18n.set_lang("ru")
    assert i18n.t("plugin message") == "сообщение плагина"
