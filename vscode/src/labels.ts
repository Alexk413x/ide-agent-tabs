export const VIA_LABEL = 'via OpenRouter';

export const commandKey = (name: string) => name.replace(/-(\w)/g, (_, c: string) => c.toUpperCase());

export const escapeMarkdown = (text: string) => text.replace(/[\\`*_{}[\]()#+\-.!|<>]/g, '\\$&');

// Markdown image, not an <img> tag: in a remote window the editor converts only Markdown link and image
// URIs to remote ones, so a file: src in raw HTML points at the UI machine's disk and the icon is missing.
const iconImage = (src: string) => `![](${src}|width=16,height=16)`;

export function agentLink(name: string, label: string, logo: string | undefined, viaLogo: string | undefined): string {
  const args = encodeURIComponent(JSON.stringify([name]));
  const img = logo ? `${iconImage(logo)} ` : '';
  const via = viaLogo ? ` ${iconImage(viaLogo)} ${VIA_LABEL}` : '';
  return `${img}[${escapeMarkdown(label)}](command:ideAgentTabs.openAgent?${args})${via}`;
}

export function statusTooltip(links: readonly string[], missing: readonly string[], mac: boolean): string {
  const lines = [
    links.length > 0 ? `Open an agent in an editor tab.  \nNew tab: **${mac ? '⌘⌥A' : 'Ctrl+Alt+A'}**` : 'No agent CLI found on PATH.',
    links.join('  \n'),
    missing.length > 0 ? `Not installed: ${missing.map(escapeMarkdown).join(', ')}` : '',
    '[$(gear) Settings](command:ideAgentTabs.openSettings)',
  ];
  return lines.filter(Boolean).join('\n\n');
}
