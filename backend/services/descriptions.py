"""Readable Markdown from preserved model cards and structured archive guidance."""
import re
from html.parser import HTMLParser
from pathlib import Path

from ..utils import safe_resolve


class CardMarkdown(HTMLParser):
    """Keep paragraph/list structure and useful links without publisher HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
        self.lists = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'iframe'):
            self.hidden += 1
        if self.hidden:
            return
        attrs = dict(attrs)
        if tag == 'p' and self.lists:
            tail = ''.join(self.parts).rsplit('\n', 1)[-1]
            if not re.fullmatch(r'\s*(?:-|\d+\.)\s*', tail):
                self.parts.append('\n')
        elif tag in ('p', 'div', 'blockquote', 'section', 'article'):
            self.parts.append('\n\n')
        elif re.fullmatch(r'h[1-6]', tag):
            self.parts.append('\n\n' + '#' * int(tag[1]) + ' ')
        elif tag == 'br':
            self.parts.append('\n')
        elif tag in ('ul', 'ol'):
            self.lists.append([tag, 0])
            self.parts.append('\n')
        elif tag == 'li':
            prefix = '- '
            if self.lists:
                self.lists[-1][1] += 1
                if self.lists[-1][0] == 'ol':
                    prefix = str(self.lists[-1][1]) + '. '
            self.parts.append('\n' + '  ' * max(0, len(self.lists) - 1) + prefix)
        elif tag in ('strong', 'b'):
            self.parts.append('**')
        elif tag in ('em', 'i'):
            self.parts.append('*')
        elif tag == 'a':
            href = attrs.get('href', '')
            safe = href.startswith(('https://', 'http://')) and not any(c in href for c in '\n\r<>')
            self.links.append(href if safe else None)
            if safe:
                self.parts.append('[')
        elif tag == 'tr':
            self.parts.append('\n')
        elif tag in ('td', 'th'):
            self.parts.append(' | ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'iframe') and self.hidden:
            self.hidden -= 1
            return
        if self.hidden:
            return
        if tag == 'p' and self.lists:
            self.parts.append('\n')
        elif tag in ('p', 'div', 'blockquote', 'section', 'article') or re.fullmatch(r'h[1-6]', tag):
            self.parts.append('\n\n')
        elif tag in ('ul', 'ol'):
            if self.lists:
                self.lists.pop()
            self.parts.append('\n\n')
        elif tag in ('strong', 'b'):
            self.parts.append('**')
        elif tag in ('em', 'i'):
            self.parts.append('*')
        elif tag == 'a' and self.links:
            href = self.links.pop()
            if href:
                self.parts.append('](<' + href + '>)')

    def handle_data(self, data):
        if not self.hidden:
            # Source HTML indentation is whitespace, not paragraph structure.
            self.parts.append(re.sub(r'\s+', ' ', data))

    def text(self):
        text = ''.join(self.parts)
        text = re.sub(r'[ \t]+\n', '\n', text)
        return re.sub(r'\n{3,}', '\n\n', text).strip()


def _prose(value):
    if not isinstance(value, str):
        return str(value)
    if re.search(r'</?[a-zA-Z][^>]*>', value):
        parser = CardMarkdown()
        parser.feed(value)
        return parser.text()
    return value.strip()


def _label(key):
    labels = {'trigger_words': 'Trigger words', 'prefix': 'Prompt prefix',
              'prompt_prefix': 'Prompt prefix', 'negative_prompt': 'Negative prompt',
              'author_version_guidance': 'Version guidance', 'author_model_guidance': 'Model guidance',
              'id': 'ID', 'url': 'URL', 'fileset_sha256': 'File-set SHA-256'}
    return labels.get(key, re.sub(r'([a-z])([A-Z])', r'\1 \2', key).replace('_', ' ').capitalize())


def _details(value, literal=False):
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if item is None or item == '' or item == [] or item == {}:
                continue
            if isinstance(item, (dict, list)):
                content = _details(item, literal)
                if content:
                    lines.append('**' + _label(key) + '**\n\n' + content)
            else:
                lines.append('**' + _label(key) + ':** ' + _details(item, literal))
        return '\n\n'.join(lines)
    if isinstance(value, list):
        return '\n'.join('- ' + _details(item, literal) for item in value if item is not None)
    text = str(value).strip()
    if literal:
        # Activation syntax such as <lora:name:1> is literal text, never HTML.
        text = re.sub(r'([\\`*_{}\[\]<>#+.!|~])', r'\\\1', text)
    return text


def build_description(manifest: dict, entry: Path) -> str:
    """Include both version and model guidance, avoiding duplicated prose."""
    sections = []
    seen = set()

    def append(text, heading=None):
        text = text.strip()
        normalized = ' '.join(text.split())
        if normalized and normalized not in seen:
            seen.add(normalized)
            sections.append(('## ' + heading + '\n\n' if heading else '') + text)

    cards = [item for item in manifest.get('files', []) if item.get('role') == 'model-card'
             and Path(item['path']).suffix.lower() in ('.md', '.txt', '.html')]
    cards.sort(key=lambda item: 0 if 'version-description' in item['path'] else 1)
    for item in cards:
        card = safe_resolve(entry, item['path'])
        if not card.is_file() or card.stat().st_size > 2 * 1024 * 1024:
            continue
        text = card.read_text(encoding='utf-8', errors='replace')
        if card.suffix.lower() == '.html':
            parser = CardMarkdown()
            parser.feed(text)
            text = parser.text()
        else:
            # HF model-card front matter is metadata, not the visible description.
            text = re.sub(r'\A---\s*\n.*?\n---\s*(?:\n|$)', '', text, count=1, flags=re.S)
        heading = 'Version notes' if 'version-description' in item['path'] else None
        append(text, heading)

    usage = manifest.get('usage') or {}
    activation = _details(usage.get('activation', {}), literal=True)
    if activation:
        append(activation, 'Activation')
    recommended = usage.get('recommended') or {}
    if isinstance(recommended, dict):
        for key, value in recommended.items():
            if value:
                append(_prose(value) if key.startswith('author_') and isinstance(value, str) else _details(value), _label(key))
    elif recommended:
        append(_details(recommended), 'Recommended settings')
    other_usage = {key: value for key, value in usage.items()
                   if key not in ('activation', 'recommended', 'previews')}
    if other_usage:
        append(_details(other_usage), 'Usage')
    license_info = manifest.get('license')
    if license_info:
        append(_details(license_info), 'License')
    requires = manifest.get('requires')
    if requires:
        append(_details(requires), 'Dependencies')
    return '\n\n'.join(sections)
