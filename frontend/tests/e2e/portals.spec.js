import { expect, test } from '@playwright/test'
import { installMocks, newState, signIn, watchConsole } from './mocks.js'

let state, errors
test.beforeEach(async ({ page }) => {
  state = newState()
  errors = watchConsole(page)
  await installMocks(page, state)
})

test('a farmer cannot use the government portal', async ({ page }) => {
  await page.goto('/government.html')
  await signIn(page)
  await expect(page.getByText(/not a government|no government|access/i).first()).toBeVisible()
  await expect(page.locator('nav.nav')).toHaveCount(0)
})

test('a farmer cannot use the researcher portal', async ({ page }) => {
  await page.goto('/research.html')
  await signIn(page)
  await expect(page.getByText('No researcher portal access')).toBeVisible()
  await expect(page.locator('nav.nav')).toHaveCount(0)
})

test('government super admin can move through every screen', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile-360', 'navigation covered on desktop')
  state.tables.gov_profiles.push({ id: 'u-farmer', full_name: 'Admin', tier: 'super_admin',
    designation: null, status: 'active', district_id: null, created_at: '2026-01-01' })
  await page.goto('/government.html')
  await signIn(page)
  const nav = page.locator('nav.nav')
  await expect(nav).toBeVisible()
  const labels = (await nav.locator('button.ni').allInnerTexts()).map((l) => l.trim())
  expect(labels.length).toBeGreaterThan(3)
  let visited = 0
  for (const l of labels) {
    await nav.getByRole('button', { name: l, exact: true }).first().click()
    // A group expands its sub-items; visit each one that is now showing.
    const subs = await nav.locator('button.si:visible').allInnerTexts()
    for (const s of subs) {
      await nav.getByRole('button', { name: s.trim(), exact: true }).first().click()
      await expect(page.getByText('This screen failed to render')).toHaveCount(0)
      visited++
    }
  }
  expect(visited).toBeGreaterThanOrEqual(10)
  expect(errors.filter((e) => !/Failed to load resource|favicon/.test(e))).toEqual([])
})

test('employee analyst can read surveys but not submit one', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile-360', 'desktop only')
  state.tables.gov_profiles.push({ id: 'u-farmer', full_name: 'An', tier: 'employee',
    designation: 'analyst', status: 'active', district_id: 'd-1', created_at: '2026-01-01',
    gov_districts: { name: 'Okara' } })
  await page.goto('/government.html')
  await signIn(page)
  const nav = page.locator('nav.nav')
  await expect(nav).toBeVisible()
  await nav.getByRole('button', { name: /Field & Data/ }).first().click()
  await nav.getByRole('button', { name: 'Field Survey', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Submit for review' })).toHaveCount(0)
})

test('researcher with train flag can upload a dataset and reach training', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile-360', 'desktop only')
  state.tables.research_profiles.push({ id: 'u-farmer', full_name: 'Res', tier: 'researcher',
    can_run_models: true, can_train_models: true, status: 'active', created_by: null,
    created_at: '2026-01-01' })
  await page.goto('/research.html')
  await signIn(page)
  const nav = page.locator('nav.nav')
  await expect(nav).toBeVisible()
  await nav.getByRole('button', { name: /Datasets/ }).first().click()
  await nav.getByRole('button', { name: 'Dataset Versioning' }).click()
  await page.locator('#ds-desc').fill('e2e snapshot')
  await page.locator('#ds-file').setInputFiles({ name: 'e2e.csv', mimeType: 'text/csv',
    buffer: Buffer.from('date,ndvi,evi,ndwi,savi,nbr,actual_yield\n2021-03-01,.6,.4,.1,.4,.3,3.1\n') })
  await page.getByRole('button', { name: 'Validate and register' }).click()
  await expect.poll(() => state.calls.some(([k, m, p]) => k === 'api' && p === '/research/datasets')).toBe(true)

  await page.getByRole('button', { name: 'Go to Train & Run' }).click()
  await expect(page.getByRole('option', { name: /e2e \(2 rows\)/ }).first()).toBeAttached()
  await page.getByRole('tab', { name: 'Train / retrain' }).click()
  await expect(page.getByRole('button', { name: /Train new candidate|Queueing/ })).toBeVisible()
})

test('researcher without flags gets no Train & Run screen', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile-360', 'desktop only')
  state.tables.research_profiles.push({ id: 'u-farmer', full_name: 'Viewer', tier: 'researcher',
    can_run_models: false, can_train_models: false, status: 'active', created_by: null,
    created_at: '2026-01-01' })
  await page.goto('/research.html')
  await signIn(page)
  await expect(page.locator('nav.nav')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Train & Run Models' })).toHaveCount(0)
  await expect(page.getByRole('tab', { name: 'Train / retrain' })).toHaveCount(0)
})
