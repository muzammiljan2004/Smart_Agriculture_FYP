import { expect, test } from '@playwright/test'
import { farm, installMocks, newState, signIn, watchConsole } from './mocks.js'

let state, errors
test.beforeEach(async ({ page }) => {
  state = newState()
  errors = watchConsole(page)
  await installMocks(page, state)
})

test('protected: no session shows the login screen, not the app', async ({ page }) => {
  await page.goto('/farmer.html')
  await expect(page.getByRole('heading', { name: 'Welcome back' })).toBeVisible()
  await expect(page.getByText('Yield Prediction')).toHaveCount(0)
})

test('wrong password shows a readable error', async ({ page }) => {
  await page.goto('/farmer.html')
  await signIn(page, 'farmer@example.invalid', 'wrong-password')
  await expect(page.getByText('Invalid login credentials')).toBeVisible()
})

test('sign up creates a session and lands on farm registration', async ({ page }) => {
  await page.goto('/farmer.html')
  await page.getByRole('button', { name: 'Sign up' }).first().click()
  await page.getByPlaceholder('you@example.com').fill('new@example.invalid')
  await page.getByPlaceholder(/8 characters/).fill('Another-Passw0rd')
  await page.locator('form').getByRole('button', { name: 'Sign up' }).click()
  await expect(page.getByRole('heading', { name: 'Register your farm' })).toBeVisible()
})

test('log in, add a farm, predict, NDVI chart, PDF, log out', async ({ page }, info) => {
  await page.goto('/farmer.html')
  await signIn(page)
  await expect(page.getByRole('heading', { name: 'Register your farm' })).toBeVisible()

  await page.getByPlaceholder(/Muhammad Aslam/).fill('Aslam')
  await page.getByRole('button', { name: 'Register farm' }).click()
  await expect.poll(() => state.tables.farms.length).toBe(1)
  expect(state.tables.farms[0]).not.toHaveProperty('owner_id', 'someone-else')

  // Predict
  if (info.project.name === 'mobile-360') {
    await page.getByRole('button', { name: /Open navigation|menu/i }).first().click()
  }
  await page.getByRole('button', { name: 'Yield Prediction' }).first().click()
  await expect(page.getByText('3.42').first()).toBeVisible()
  await expect(page.getByText(/No wheat yield records/)).toBeVisible()

  // PDF
  const dl = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Download PDF' }).click()
  expect((await dl).suggestedFilename()).toMatch(/yield-report\.pdf$/)

  // NDVI chart
  if (info.project.name === 'mobile-360') {
    await page.getByRole('button', { name: /Open navigation|menu/i }).first().click()
  }
  await page.getByRole('button', { name: 'Crop Monitoring' }).first().click()
  await expect(page.getByRole('img', { name: /NDVI for this field/ }).first()).toBeVisible()

  // Log out
  if (info.project.name === 'mobile-360') {
    await page.getByRole('button', { name: /Open navigation|menu/i }).first().click()
  }
  await page.getByRole('button', { name: 'Sign out' }).first().click()
  await expect(page.getByRole('heading', { name: 'Welcome back' })).toBeVisible()
})

test('every farmer page loads without console errors', async ({ page }, info) => {
  state.tables.farms.push(farm())
  await page.goto('/farmer.html')
  await signIn(page)
  for (const label of ['Dashboard', 'Farms', 'Crop Monitoring', 'Yield Prediction',
                       'Field Intelligence', 'Alerts', 'Reports', 'Settings']) {
    if (info.project.name === 'mobile-360') {
      await page.getByRole('button', { name: /Open navigation|menu/i }).first().click()
    }
    await page.getByRole('button', { name: label }).first().click()
    await page.waitForTimeout(300)
  }
  expect(errors.filter((e) => !/favicon|Failed to load resource/.test(e))).toEqual([])
})

test('no service_role key reaches the browser on a fresh load', async ({ page }) => {
  const bodies = []
  page.on('response', async (r) => {
    if (/\.(js|jsx|mjs|html)(\?|$)/.test(r.url()) || r.url().endsWith('/')) {
      try { bodies.push(await r.text()) } catch { /* redirects have no body */ }
    }
  })
  await page.goto('/farmer.html')
  await page.waitForLoadState('networkidle')
  const all = bodies.join('\n')
  // The WORD service_role appears in source comments; what must never appear
  // is a key: a JWT whose role claim is service_role, or an sb_secret_ key.
  expect(all).not.toMatch(/sb_secret_[\w-]{20,}/)
  expect(all).not.toMatch(/SUPABASE_SERVICE_ROLE_KEY\s*[:=]\s*["']?eyJ/)
  for (const m of all.matchAll(/eyJ[\w-]{8,}\.(eyJ[\w-]{8,})\.[\w-]{8,}/g)) {
    const role = JSON.parse(Buffer.from(m[1], 'base64url').toString()).role
    expect(role).not.toBe('service_role')
  }
  const storage = await page.evaluate(() => JSON.stringify(localStorage))
  expect(storage).not.toMatch(/"role":\s*"service_role"/)
})

test('map picker: tapping the map places the pin', async ({ page }, info) => {
  test.skip(info.project.name !== 'mobile-360', 'touch placement is the mobile check')
  await page.goto('/farmer.html')
  await signIn(page)
  const map = page.locator('.leaflet-container').first()
  await expect(map).toBeVisible()
  const before = await page.locator('input[inputmode="decimal"], input[type="number"]').evaluateAll(
    (els) => els.map((e) => e.value))
  const box = await map.boundingBox()
  await page.touchscreen.tap(box.x + box.width * 0.3, box.y + box.height * 0.3)
  await page.waitForTimeout(300)
  const after = await page.locator('input[inputmode="decimal"], input[type="number"]').evaluateAll(
    (els) => els.map((e) => e.value))
  expect(after).not.toEqual(before)
})

test('mobile: no horizontal scroll at 360 px', async ({ page }, info) => {
  test.skip(info.project.name !== 'mobile-360', 'mobile only')
  state.tables.farms.push(farm())
  await page.goto('/farmer.html')
  await signIn(page)
  await page.waitForTimeout(500)
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflow).toBeLessThanOrEqual(1)
})
