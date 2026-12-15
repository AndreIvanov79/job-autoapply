from autoapply.filters import quick_exclude, scorer_rules


def test_php_and_go_titles_are_excluded(cfg):
    assert quick_exclude("Senior PHP Developer\nПо фильтру: x", cfg)
    assert quick_exclude("Golang Engineer\nSkills: go, kubernetes", cfg)
    assert quick_exclude("Backend Go developer", cfg)


def test_go_inside_urls_and_words_is_not_a_stack(cfg):
    assert not quick_exclude("Python developer https://hirify.me/go/123", cfg)
    assert not quick_exclude("Java developer — Go-to-market team", cfg)


def test_mixed_stacks_are_left_to_the_model(cfg):
    assert not quick_exclude("Go / Python Backend Engineer", cfg)


def test_js_only_needs_java_or_python(cfg):
    assert quick_exclude("Frontend developer\nSkills: react, typescript", cfg)
    assert not quick_exclude("Fullstack developer\nSkills: react, java, spring", cfg)


def test_qa_is_exempt_from_the_js_rule_by_default(cfg, make_cfg):
    assert not quick_exclude("QA Automation Engineer\nSkills: playwright, typescript", cfg)
    strict = make_cfg({"matching": {"js_only_applies_to_qa": True}})
    assert quick_exclude("QA Automation Engineer\nSkills: playwright, typescript", strict)


def test_industries(cfg):
    assert quick_exclude("Java Developer (iGaming)", cfg)
    assert quick_exclude("Python developer — Web3 / DeFi", cfg)
    assert not quick_exclude("Python developer — a game changer for logistics", cfg)


def test_no_rules_no_exclusions(make_cfg):
    open_cfg = make_cfg({"matching": {"exclude_stacks": [], "js_only_requires": [], "exclude_industries": []}})
    assert not quick_exclude("Senior PHP Developer", open_cfg)
    assert scorer_rules(open_cfg) == ""


def test_scorer_rules_mention_the_ui_language(cfg):
    from autoapply import i18n

    i18n.set_lang("ru")
    assert "Russian" in scorer_rules(cfg)
    assert quick_exclude("Senior PHP Developer", cfg) == "стек PHP"
