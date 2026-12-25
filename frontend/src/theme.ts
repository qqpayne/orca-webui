import { definePreset, palette, type ColorScale } from '@primeuix/themes'
import Aura from '@primeuix/themes/aura'

export const colors = {
  surface: {
    base: '#ffffff',
    canvas: '#f5f7f8',
    soft: '#eef2f4',
    hover: '#f1f5f5',
    muted: '#e8eeed',
  },
  text: {
    base: '#172733',
    secondary: '#40565d',
    muted: '#556b73',
    subtle: '#5e737b',
  },
  border: {
    base: '#dbe2e5',
    subtle: '#e8edef',
    control: '#b1c0c3',
    strong: '#82979e',
  },
  accent: {
    base: '#176e68',
    hover: '#145e58',
    active: '#104d48',
    tint: '#f9fcfb',
    soft: '#e1f2ef',
    softActive: '#cde9e5',
  },
  success: { base: '#19704d', soft: '#e1f2e9' },
  danger: { base: '#9d2b28', soft: '#fff0ef' },
  info: { base: '#17627c', soft: '#def1f8' },
  warning: { base: '#8c5a14', soft: '#fff1da' },
  log: { surface: '#182a31', text: '#e2eeee' },
  shadow: '#203b3810',
} as const

export const theme = definePreset(Aura, {
  extend: { orca: colors },
  primitive: {
    red: { ...(palette(colors.danger.base) as ColorScale), 50: colors.danger.soft },
  },
  semantic: {
    primary: {
      ...(palette(colors.accent.base) as ColorScale),
      50: '{orca.accent.soft}',
      100: '{orca.accent.soft.active}',
      500: '{orca.accent.base}',
      600: '{orca.accent.hover}',
      700: '{orca.accent.active}',
    },
    colorScheme: {
      light: {
        surface: {
          0: '{orca.surface.base}',
          50: '{orca.surface.canvas}',
          100: '{orca.surface.soft}',
          200: '{orca.border.base}',
          300: '{orca.border.control}',
          400: '{orca.border.strong}',
          500: '{orca.text.subtle}',
          600: '{orca.text.muted}',
          700: '{orca.text.secondary}',
          800: '{orca.log.surface}',
          900: '{orca.text.base}',
          950: '{orca.text.base}',
        },
        primary: { contrastColor: '{orca.surface.base}' },
        highlight: { color: '{primary.hover.color}', focusColor: '{primary.active.color}' },
      },
    },
  },
  components: {
    button: {
      colorScheme: {
        light: {
          outlined: { primary: { borderColor: '{primary.color}', color: '{primary.hover.color}' } },
        },
      },
    },
  },
})
