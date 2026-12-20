export function calcDiscount(amount, isVip) {
  if (amount >= 100 && isVip) {
    return amount - 20;
  }
  return amount;
}
