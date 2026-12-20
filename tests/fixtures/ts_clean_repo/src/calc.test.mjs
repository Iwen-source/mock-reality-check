import test from 'node:test';
import assert from 'node:assert/strict';
import { calcDiscount } from './calc.mjs';

test('applies discount for VIP order at boundary and above', () => {
  assert.equal(calcDiscount(100, true), 80);
  assert.equal(calcDiscount(150, true), 130);
});

test('does not apply discount for non-VIP or small order', () => {
  assert.equal(calcDiscount(99, true), 99);
  assert.equal(calcDiscount(150, false), 150);
});
