import { test, expect } from '@playwright/test';
import { mockBootstrap } from './mock-bootstrap';

test.describe('MessagePilot Homepage', () => {
  test.beforeEach(async ({ page }) => {
    await mockBootstrap(page);
  });
  test('should load the homepage successfully', async ({ page }) => {
    await page.goto('/');

    await expect(
      page.getByRole('heading', {
        name: 'Write clearer messages for every platform.',
      })
    ).toBeVisible();
  });

  test('should display the message input form', async ({ page }) => {
    await page.goto('/');

    await expect(page.getByLabel('Raw Message')).toBeVisible();
    await expect(page.getByLabel('Target Platform')).toBeVisible();
    await expect(
      page.getByRole('button', { name: /Generate/ }).last()
    ).toBeVisible();
  });

  test('should expand additional context controls', async ({ page }) => {
    await page.goto('/');

    await page.getByRole('button', {
      name: /Additional Context/,
    }).click();

    await expect(
      page.getByLabel('Relationship (Optional)')
    ).toBeVisible();

    await expect(
      page.getByLabel('Tone (Optional)')
    ).toBeVisible();

    await expect(page.getByLabel('Language')).toBeVisible();
  });
});

