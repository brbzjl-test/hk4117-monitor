// Run with the bundled Playwright package on NODE_PATH; uses isolated test data and no camera.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const path = require('node:path');
const {chromium} = require('playwright');

const fixture = `
import signal, tempfile, threading, time
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from hk4117.server import CameraWorker, ViewerHandler
from hk4117.protocol import RadiometricFrame

with tempfile.TemporaryDirectory(prefix='hk4117-region-ui-') as directory:
    with patch('hk4117.server.DATA', Path(directory)):
        worker = CameraWorker()
    worker.update_config({'mode':'manual'})
    worker.phase = 'manual'
    values = [22.0] * (120 * 160)
    values[5 * 120 + 5] = 100.0
    values[80 * 120 + 60] = 32.0
    worker._publish(RadiometricFrame(120, 160, tuple(values), b'', time.time()), track_sample=False)
    now = time.time()
    worker.history.add_sample(started_at=now-10, ended_at=now, average_max=32,
        peak_max=32, frame_count=1, capture_mode='frmi', first_frame_png=worker.png, first_frame_at=now-10)
    handler = type('RegionPreview', (ViewerHandler,), {'worker':worker})
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    def stop(*args):
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    print(f'http://127.0.0.1:{httpd.server_port}/', flush=True)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
`;

(async () => {
  const child = spawn(path.resolve('.venv/bin/python'), ['-u', '-c', fixture], {stdio:['ignore','pipe','inherit']});
  const lines = createInterface({input:child.stdout});
  let browser;
  try {
    const url = await new Promise((resolve,reject) => {
      lines.once('line', resolve);
      child.once('error', reject);
      child.once('exit', code => reject(new Error(`Fixture exited: ${code}`)));
    });
    browser = await chromium.launch({channel:'chrome', headless:true});
    const page = await browser.newPage({viewport:{width:1280,height:960}});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(url);
    await page.waitForFunction(() => document.querySelector('#liveMax').textContent === '100.0°C');
    await page.waitForFunction(() => document.querySelector('#thermal').naturalWidth > 0);

    async function drag(from, to) {
      await page.locator('#selectRegion').click();
      await page.locator('#thermal').scrollIntoViewIfNeeded();
      const box = await page.locator('#thermal').boundingBox();
      await page.mouse.move(box.x + box.width*from[0], box.y + box.height*from[1]);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width*to[0], box.y + box.height*to[1], {steps:10});
      const saved = page.waitForResponse(r => r.url().endsWith('/api/region') && r.request().method() === 'POST');
      await page.mouse.up();
      const response = await saved;
      assert.equal(response.status(), 200);
      await page.waitForFunction(() => document.querySelector('#liveMax').textContent === '32.0°C');
      return (await response.json()).config.measurement_region;
    }

    const forward = await drag([.25,.25],[.75,.75]);
    assert.equal(forward.x0, .25);
    assert.equal(forward.y0, .25);
    assert.equal(await page.locator('#regionBox').isVisible(), true);
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#liveMax').textContent === '32.0°C');
    assert.equal(await page.locator('#regionSummary').textContent(), '测温范围：框选区域');
    const reverse = await drag([.75,.75],[.25,.25]);
    assert.deepEqual(reverse, forward);

    // Cancel never writes a new region, and dragging on a resized image uses the same sensor area.
    await page.locator('#selectRegion').click();
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#selectRegion').getAttribute('aria-pressed'), 'false');
    await page.setViewportSize({width:430,height:900});
    const narrow = await drag([.25,.25],[.75,.75]);
    assert.deepEqual(narrow, forward);
    await page.setViewportSize({width:1280,height:960});
    if (process.argv[2]) await page.locator('.grid').screenshot({path:process.argv[2]});

    const inside = await page.request.get(url + 'api/temperature?x=60&y=80');
    assert.equal((await inside.json()).temperature, 32);
    const outside = await page.request.get(url + 'api/temperature?x=5&y=5');
    assert.equal(outside.status(), 400);
    const csv = await page.request.get(url + 'snapshot.csv');
    assert.equal((await csv.text()).includes('100.000'), false);
    const bad = await page.request.post(url + 'api/region', {data:{measurement_region:{x0:0,y0:0,x1:0,y1:1}}});
    assert.equal(bad.status(), 400);

    await page.locator('#resetRegion').click();
    await page.waitForFunction(() => document.querySelector('#liveMax').textContent === '100.0°C');
    assert.equal(await page.locator('#regionBox').isHidden(), true);
    assert.equal((await (await page.request.get(url + 'api/config')).json()).measurement_region, null);
    const downloaded = page.waitForEvent('download');
    await page.locator('#exportPhotos').click();
    const download = await downloaded;
    assert.match(download.suggestedFilename(), /^hk4117-photos_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.zip$/);
    assert.equal(await download.failure(), null);
    await page.waitForFunction(() => document.querySelector('#photoExportMessage').textContent.includes('1 张照片'));
    await page.locator('#historyStart').fill('2000-01-01T00:00');
    await page.locator('#historyEnd').fill('2000-01-02T00:00');
    await page.locator('#exportPhotos').click();
    await page.waitForFunction(() => document.querySelector('#photoExportMessage').textContent === '所选时间内没有已保存的照片');
    assert.equal(await page.locator('#exportPhotos').isEnabled(), true);
    assert.deepEqual(errors, []);
    console.log('PASS: browser region controls, temperature API, CSV, bulk photo download and empty range');
  } finally {
    if (browser) await browser.close();
    lines.close();
    const exited = new Promise(resolve => child.once('exit', resolve));
    child.kill('SIGTERM');
    await exited;
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
