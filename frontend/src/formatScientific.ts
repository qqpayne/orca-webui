export function formatScientific(value: number): string {
  const [mantissa, exponent] = value.toExponential(5).split('e')
  return `${Number(mantissa)}e${exponent}`
}
