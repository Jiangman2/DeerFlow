// Exercise the built Vue application. All requests stay in this browser fixture.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createRequire } = require('node:module');
let chromium;
try {
  ({ chromium } = createRequire(path.resolve(__dirname, '../../../frontend/package.json'))('@playwright/test'));
} catch (error) {
  if (error.code !== 'MODULE_NOT_FOUND') throw error;
  ({ chromium } = require('playwright'));
}

const root = path.resolve(process.argv[2] || 'dist');
const kbId = 'e07b46a1-2de2-4163-997e-123456789012';
const origin = 'http://weknora.test';
const warning = /每[批次]最多上传 10 个文件，当前共 11 个|Upload at most 10 files per batch \(11 selected/;
const filenames = (count, offset = 0) => Array.from({ length: count }, (_, i) => 'sample-' + (offset + i) + '.txt');

async function serve(page, admin, uploads) {
  const tenant = { id: 10000, name: 'Test workspace' };
  const user = { id: 'fixture', username: 'fixture', is_system_admin: admin };
  const session = { user, tenant, active_tenant: tenant, memberships: [{ tenant_id: tenant.id, role: 'owner' }],
    ui_policy: { mode: admin ? 'system_admin' : 'personal_workspace_owner', full_ui: admin } };
  const kb = { id: kbId, tenant_id: tenant.id, creator_id: user.id, name: 'Fixture', type: 'document',
    summary_model_id: 'test', embedding_model_id: 'test', storage_backend_id: 'test', chunking_config: {} };
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname;
    if (url.origin !== origin) return route.abort();
    if (p.startsWith('/api/')) {
      if (p === '/api/weknora/sso-session') return route.fulfill({ json: { success: true, token: 'fixture', ...session } });
      let data = [];
      if (p.endsWith('/auth/me')) data = session;
      if (p === '/api/v1/knowledge-bases/' + kbId) data = kb;
      if (p === '/api/v1/knowledge-bases') data = [kb];
      if (req.method() === 'POST' && p === '/api/v1/knowledge-bases/' + kbId + '/knowledge/file') {
        const filename = req.postDataBuffer()?.toString().match(/filename="([^"]+)"/);
        uploads.push(filename?.[1]);
        data = { id: 'file-' + uploads.length, parse_status: 'pending' };
      }
      return route.fulfill({ json: { success: true, data } });
    }
    const file = path.join(root, p.startsWith('/platform/') ? 'index.html' : p);
    if (!fs.statSync(file, { throwIfNoEntry: false })?.isFile()) return route.fulfill({ status: 404, body: '' });
    const contentType = { '.js': 'text/javascript', '.html': 'text/html', '.css': 'text/css' }[path.extname(file)];
    return route.fulfill({ path: file, contentType });
  });
}

async function selectFiles(input, names) {
  await input.setInputFiles(names.map(name => ({ name, mimeType: 'text/plain', buffer: Buffer.from('test') })));
}

async function check(browser, { kind, count, expected, admin = false, append = 0 }) {
  const page = await browser.newPage({ locale: 'zh-CN', serviceWorkers: 'block' });
  const uploads = [];
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'weknora-upload-test-'));
  try {
    await serve(page, admin, uploads);
    await page.addInitScript(() => {
      // Use a returning user so the first-visit tour does not cover the submit button.
      for (const key of ['weknora:new-user-guide-done:v1', 'weknora:assistant-entry-guide-done:v0.9.0',
                         'weknora:contextual-guide-kb-detail:v1']) localStorage.setItem(key, '1');
    });
    await page.goto(origin + '/platform/knowledge-bases/' + kbId);
    const picker = page.locator('input[type=file]:not([webkitdirectory])').first();
    await picker.waitFor({ state: 'attached' });
    const names = filenames(count);
    if (kind === 'folder') {
      const nested = path.join(folder, 'subfolder');
      fs.mkdirSync(nested);
      names.forEach((name, i) => fs.writeFileSync(path.join(i % 2 ? nested : folder, name), 'test'));
      await page.locator('input[webkitdirectory]').first().setInputFiles(folder);
    } else if (kind === 'drop') {
      await page.evaluate(names => {
        const dataTransfer = new DataTransfer();
        names.forEach(name => dataTransfer.items.add(new File(['test'], name, { type: 'text/plain' })));
        document.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer }));
      }, names);
    } else {
      await selectFiles(picker, names);
    }
    const confirm = page.locator('.modal-footer button').last();
    if (append) {
      await confirm.waitFor();
      await selectFiles(page.locator('input[type=file]:not([webkitdirectory])').last(), filenames(append, count));
    }
    if (!expected || append) await page.getByText(warning).first().waitFor();
    if (expected) {
      await confirm.click();
      const deadline = Date.now() + 10000;
      while (uploads.length < expected && Date.now() < deadline) await page.waitForTimeout(50);
      assert.deepEqual(uploads.map(name => name?.split('/').pop()).sort(), filenames(expected).sort());
    } else {
      assert.equal(await confirm.isVisible(), false);
      assert.deepEqual(uploads, []);
    }
    const selection = append ? count + '+' + append : String(count);
    console.log('%s %s %s => %d uploads', admin ? 'system admin' : 'workspace owner', kind, selection, expected);
  } finally {
    await page.close();
    fs.rmSync(folder, { recursive: true, force: true });
  }
}

(async () => {
  fs.accessSync(path.join(root, 'index.html'));
  const browser = await chromium.launch({ executablePath: process.env.WK_TEST_BROWSER || undefined });
  try {
    for (const kind of ['picker', 'folder', 'drop']) {
      await check(browser, { kind, count: 10, expected: 10 });
      await check(browser, { kind, count: 11, expected: 0 });
    }
    await check(browser, { kind: 'picker', count: 6, append: 5, expected: 6 });
    await check(browser, { kind: 'picker', count: 11, expected: 11, admin: true });
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
