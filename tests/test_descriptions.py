"""Preserve source meaning while turning imported guidance into readable sections."""
from backend.services.descriptions import CardMarkdown, build_description


def test_html_preserves_paragraphs_lists_headings_and_links(tmp_path):
    (tmp_path / 'model.html').write_text('<h2>How to use</h2><p>First paragraph.</p><p>Second paragraph.</p><ol><li>Load model</li><li>Use <strong>exact trigger</strong></li></ol><p><a href="https://example.com/guide">Guide</a></p><script>hidden script</script><style>hidden style</style>')
    result = build_description({'files': [{'path': 'model.html', 'role': 'model-card'}]}, tmp_path)
    assert '## How to use' in result
    assert 'First paragraph.\n\nSecond paragraph.' in result
    assert '1. Load model' in result
    assert '2. Use **exact trigger**' in result
    assert '[Guide](<https://example.com/guide>)' in result
    assert 'hidden script' not in result
    assert 'hidden style' not in result
    assert '<p>' not in result


def test_keeps_version_and_model_descriptions_without_duplicate_recommendations(tmp_path):
    (tmp_path / 'model-description.html').write_text('<p>General model guidance.</p>')
    (tmp_path / 'version-description.html').write_text('<p>Version specific steps.</p>')
    manifest = {'files': [{'path': 'model-description.html', 'role': 'model-card'},
                          {'path': 'version-description.html', 'role': 'model-card'}],
                'usage': {'recommended': {'author_model_guidance': 'General model guidance.',
                                          'author_version_guidance': 'Version specific steps.'}}}
    result = build_description(manifest, tmp_path)
    assert result.count('General model guidance.') == 1
    assert result.count('Version specific steps.') == 1
    assert result.index('Version specific steps.') < result.index('General model guidance.')


def test_structured_usage_is_readable_without_json_or_preview_paths(tmp_path):
    result = build_description({'files': [], 'usage': {
        'activation': {'trigger_words': ['exact trigger', 'another trigger'], 'prompt_prefix': 'Use this prefix'},
        'previews': ['previews/example.mp4'], 'recommended': {'steps': 20, 'cfg_scale': 3.5}},
        'license': {'id': 'MIT', 'url': 'https://example.com/license'}}, tmp_path)
    assert '## Activation' in result
    assert '- exact trigger' in result
    assert '**Prompt prefix:** Use this prefix' in result
    assert '## Steps\n\n20' in result
    assert '## Cfg scale\n\n3.5' in result
    assert '**ID:** MIT' in result
    assert 'previews/example' not in result
    assert '{' not in result
    assert 'trigger_words' not in result


def test_huggingface_front_matter_is_not_description(tmp_path):
    (tmp_path / 'README.md').write_text('---\nlicense: mit\ntags:\n- example\n---\n# Model\n\nUseful description.')
    result = build_description({'files': [{'path': 'README.md', 'role': 'model-card'}]}, tmp_path)
    assert result == '# Model\n\nUseful description.'


def test_html_blocks_cannot_supply_executable_link_markup():
    parser = CardMarkdown()
    parser.feed('<p>Safe <a href="javascript:alert(1)">text</a></p><iframe>hidden</iframe>')
    assert parser.text() == 'Safe text'


def test_activation_markup_is_preserved_as_literal_text(tmp_path):
    result = build_description({'files': [], 'usage': {'activation': {
        'trigger_words': ['<lora:my_model:1>', 'a_b'],
    }}}, tmp_path)
    assert 'my' in result and 'model' in result
    assert r'\<lora:my\_model:1\>' in result
    assert r'a\_b' in result


def test_paragraphs_inside_list_items_remain_list_items():
    parser = CardMarkdown()
    parser.feed('<ul><li><p>First step</p></li><li><p>Second step</p></li></ul>')
    text = parser.text()
    assert '- First step' in text
    assert '- Second step' in text
