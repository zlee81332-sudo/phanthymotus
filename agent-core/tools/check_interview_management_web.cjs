/* Run against demo_interview_management_web.py only; all credentials are fixtures.
 * NODE_PATH may point to a local Playwright installation. No production targets.
 */
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
const fs = require('node:fs/promises');
const path = require('node:path');
(async()=>{
    const browser=await chromium.launch({headless:true});
    try {
        const errors=[];
        const admin=await browser.newPage({viewport:{width:1200,height:950}});
        const examiner=await browser.newPage({viewport:{width:390,height:844}});
        for(const page of [admin,examiner]) page.on('pageerror',e=>errors.push(e.message));
        async function login(page,role) {
            await page.goto('http://127.0.0.1:18679/interview-management.html');
            await page.locator('#token').fill('demo-only-'+role+'-not-a-real-credential-'+'x'.repeat(32));
            await page.locator('#login-form button').click();
            await page.locator('#workspace').waitFor({state:'visible'});
        }
        await login(admin,'admin');
        assert.equal(await admin.locator('#token').inputValue(),'');
        await admin.locator('#create-form button').click();
        await admin.locator('#state').filter({hasText:'待确认考官'}).waitFor();
        await admin.locator('#bind-form button').click();
        await admin.locator('#state').filter({hasText:'待设时'}).waitFor();
        const old=await admin.locator('#scene-id').textContent();
        await login(examiner,'examiner');
        await examiner.locator('#minutes').fill('60');
        await examiner.locator('#configure-form button').click();
        await examiner.locator('#start').waitFor({state:'visible'});
        // Let the server commit START, then drop the HTTP response to the page.
        const keys=[]; let deadline;
        await examiner.route('**/api/interview-management/sessions/*/start',async route=>{
            keys.push(route.request().headers()['idempotency-key']);
            if(keys.length===1) {const response=await route.fetch();deadline=(await response.json()).session.deadline_at;await route.abort('failed');}
            else {const response=await route.fetch(); assert.equal((await response.json()).session.deadline_at,deadline);await route.fulfill({response});}
        });
        await examiner.locator('#start').click();
        await examiner.locator('#retry').waitFor({state:'visible'});
        assert.equal(await examiner.locator('#minutes').isDisabled(),true);
        await examiner.locator('#retry').click();
        await examiner.locator('#state').filter({hasText:'进行中'}).waitFor();
        assert.equal(keys.length,2);assert.equal(keys[0],keys[1]);
        assert.equal(await examiner.locator('#retry').isHidden(),true);
        assert.equal(await examiner.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
        assert.equal(await examiner.evaluate(()=>localStorage.length+sessionStorage.length),0);
        if(process.env.INTERVIEW_SCREENSHOT_DIR) {
            await fs.mkdir(process.env.INTERVIEW_SCREENSHOT_DIR,{recursive:true});
            await examiner.screenshot({path:path.join(process.env.INTERVIEW_SCREENSHOT_DIR,'management-mobile.png'),fullPage:true});
        }
        examiner.on('dialog',dialog=>dialog.accept());
        await examiner.locator('#end').click();
        await examiner.locator('#state').filter({hasText:'已结束'}).waitFor();
        await admin.locator('#refresh').click();
        await admin.locator('#state').filter({hasText:'已结束'}).waitFor();
        await admin.locator('#create-form button').click();
        await admin.locator('#state').filter({hasText:'待确认考官'}).waitFor();
        assert.notEqual(await admin.locator('#scene-id').textContent(),old);
        if(process.env.INTERVIEW_SCREENSHOT_DIR) await admin.screenshot({path:path.join(process.env.INTERVIEW_SCREENSHOT_DIR,'management-desktop.png'),fullPage:true});
        admin.on('dialog',dialog=>dialog.accept());
        await admin.locator('#void').click();
        await admin.locator('#state').filter({hasText:'已结束'}).waitFor();
        // The examiner can now create a new scene without the administrator.
        await examiner.locator('#create-form button').click();
        await examiner.locator('#state').filter({hasText:'待设时'}).waitFor();
        assert.equal(await examiner.locator('#bind-form').isHidden(),true);
        assert.equal(await examiner.locator('#bound').textContent(),'已确认');
        await examiner.locator('#end').filter({hasText:'取消场次'}).click();
        await examiner.locator('#state').filter({hasText:'已结束'}).waitFor();
        await examiner.reload();await examiner.locator('#login').waitFor({state:'visible'});
        assert.equal(await examiner.locator('#workspace').isHidden(),true);
        await admin.locator('#logout').click();
        assert.equal(await admin.locator('#scene-id').textContent(),'');
        assert.deepEqual(errors,[]);
        console.log('PASS: admin create/bind → examiner configure/start → lost response/idempotent retry → end → new scene/void → examiner self-create/automatic binding/cancel; mobile layout, no credential storage, reload/logout reset, no browser script errors.');
    } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
