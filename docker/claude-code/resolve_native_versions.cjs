// Resolve official native releases without executing vendor installers.
async function read(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error(`Release lookup failed: HTTP ${response.status}`);
  return response.text();
}

async function main() {
  const [cursorInstaller, grokStable, jcode, hermes] = await Promise.all([
    read('https://cursor.com/install'), read('https://x.ai/cli/stable'),
    latestGithubRelease('1jehuang/jcode'),
    latestGithubRelease('NousResearch/hermes-agent'),
  ]);
  const cursor = cursorInstaller.match(/https:\/\/downloads\.cursor\.com\/lab\/(\d{4}\.\d{2}\.\d{2}-[a-zA-Z0-9]+)\//);
  const grok = grokStable.trim();
  if (!cursor || !/^\d+\.\d+\.\d+(?:-[A-Za-z0-9._]+)?$/.test(grok)) {
    throw new Error('Invalid native CLI release metadata; image was not rebuilt');
  }
  console.log(`CURSOR_VERSION ${cursor[1]}`);
  console.log(`GROK_BUILD_VERSION ${grok}`);
  console.log(`JCODE_VERSION ${jcode}`);
  console.log(`HERMES_RELEASE ${hermes}`);
}

// Tag of a repository's latest GitHub release, from the redirect of
// /releases/latest (no API token, no rate-limited JSON endpoint).
async function latestGithubRelease(repo) {
  const response = await fetch(`https://github.com/${repo}/releases/latest`, {
    redirect: 'follow', signal: AbortSignal.timeout(15000),
  });
  const match = response.url.match(/\/releases\/tag\/([A-Za-z0-9._-]+)$/);
  if (!response.ok || !match) {
    throw new Error(`Release lookup failed for ${repo}; image was not rebuilt`);
  }
  return match[1];
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });
