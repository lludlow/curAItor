import MarkdownIt from 'markdown-it';

// Publisher HTML is always escaped. Markdown-it also rejects unsafe link schemes.
const markdown = new MarkdownIt({ html: false, breaks: true, linkify: false });
const renderLink = markdown.renderer.rules.link_open || ((tokens, index, options, env, renderer) => renderer.renderToken(tokens, index, options));
markdown.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
  tokens[index].attrSet('target', '_blank');
  tokens[index].attrSet('rel', 'noopener noreferrer');
  return renderLink(tokens, index, options, env, renderer);
};
// Descriptions should not fetch external tracking images or embed remote media.
markdown.renderer.rules.image = (tokens, index) => markdown.utils.escapeHtml(tokens[index].content || '');

export function renderDescription(content) {
  return markdown.render(content || '');
}
