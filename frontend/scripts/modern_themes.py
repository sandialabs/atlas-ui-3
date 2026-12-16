"""Modern, non-retro Atlas themes and safe accent presets (issue #1308).

Imported by build-retro-catalog.py, which writes the outputs alongside the
retro catalog so a single ``--check`` keeps every generated theme asset in
sync. Nothing here reads remote resources: each theme is a handful of hex
seeds, and every color the browser sees is derived from them with the same
WCAG contrast math the retro generator uses.

Outputs (always bundled, independent of VITE_FEATURE_RETRO_THEMES and
FEATURE_RETRO_THEMES_ENABLED):

- ``modernThemes.generated.css``: per-theme gray ramp, accent/focus/fill
  variables and AA (AAA for the high-contrast themes) content aliases, plus
  one block per (theme, accent preset) pair for the Light, Dark and modern
  themes. Retro themes keep their own identity and get no accent overrides.
- ``modernThemes.generated.js``: catalog entries, the accent preset list and
  the IDs that accept an accent override.
"""
import json
import re

HEX = re.compile(r'^#(?:[0-9a-fA-F]{6})$')

# WCAG minimums, with the same small safety margin the retro generator uses.
AA_TEXT, AAA_TEXT, NON_TEXT = 4.55, 7.1, 3.1


def rgb(value):
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise ValueError(f'Theme colors must be #rrggbb hex, got {value!r}')
    digits = value[1:].lower()
    return tuple(int(digits[i:i + 2], 16) for i in (0, 2, 4))


def hexcolor(color):
    return '#%02x%02x%02x' % tuple(color)


def css_rgb(color):
    return ' '.join(str(x) for x in color)


def blend(a, b, t):
    return tuple(round(x * (1 - t) + y * t) for x, y in zip(a, b))


def luminance(color):
    vals = []
    for v in color:
        v /= 255
        vals.append(v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
    return .2126 * vals[0] + .7152 * vals[1] + .0722 * vals[2]


def contrast(a, b):
    first, second = sorted((luminance(a), luminance(b)))
    return (second + .05) / (first + .05)


BLACK, WHITE = (0, 0, 0), (255, 255, 255)


def high_contrast(surface):
    return max((BLACK, WHITE), key=lambda c: contrast(c, surface))


def closest_passing(seed, surfaces, minimum):
    """The shade of `seed` closest to it that reaches `minimum` on every surface."""
    choices = [blend(seed, end, step / 100) for end in (BLACK, WHITE) for step in range(101)]
    eligible = [c for c in choices if all(contrast(c, bg) >= minimum for bg in surfaces)]
    if not eligible:
        raise ValueError(f'No shade of {hexcolor(seed)} reaches {minimum}:1 on {surfaces}')
    return min(eligible, key=lambda c: sum((x - y) ** 2 for x, y in zip(c, seed)))


def dimmest_passing(fg, toward, surfaces, minimum):
    """Blend `fg` toward `toward` as far as possible while it keeps `minimum`."""
    if not all(contrast(fg, bg) >= minimum for bg in surfaces):
        return closest_passing(fg, surfaces, minimum)
    best = fg
    for step in range(1, 101):
        candidate = blend(fg, toward, step / 100)
        if not all(contrast(candidate, bg) >= minimum for bg in surfaces):
            break
        best = candidate
    return best


def hover_surface(surface, toward, amount, foregrounds, minimum):
    """A tint of `surface` (hover row, border) that keeps text readable on it."""
    for step in range(round(amount * 100), -1, -1):
        candidate = blend(surface, toward, step / 100)
        if all(contrast(candidate, fg) >= minimum for fg in foregrounds):
            return candidate
    raise ValueError('Unusable hover surface')


def fill_pair(seed, minimum):
    """(fill, text) for a solid accent button or bubble: nearest shade of
    `seed` on which white or black text reaches `minimum`."""
    text = high_contrast(seed)
    if contrast(text, seed) >= minimum:
        return seed, text
    away = BLACK if text == WHITE else WHITE
    for step in range(1, 101):
        candidate = blend(seed, away, step / 100)
        if contrast(text, candidate) >= minimum:
            return candidate, text
    raise ValueError('Unusable accent fill')


# ---------------------------------------------------------------------------
# Catalog. Palettes follow each project's published colors (all MIT licensed:
# Nord, Catppuccin, Tokyo Night, Gruvbox, Solarized, Rose Pine). Only the hex
# values are used; no assets, fonts or code are copied.
#   page   -> gray-900 (app background)
#   panel  -> gray-800 (conversation panels, cards, header)
#   raised -> gray-700 (controls, hover rows)
#   fg     -> gray-100 (body text); other text steps are derived from it
# ---------------------------------------------------------------------------
MODERN_THEMES = (
    # Comfort and reading.
    dict(id='oled-black', name='OLED Black', group='Modern', era='Modern · Comfort',
         mode='dark', page='#000000', panel='#0b0b0c', raised='#1a1a1c', fg='#ececec',
         accent='#4ea1ff', description='Pure black background with hairline borders for night use',
         tags=('oled', 'black', 'night', 'battery')),
    dict(id='warm-paper', name='Warm Paper', group='Modern', era='Modern · Comfort',
         mode='light', page='#fbf7ee', panel='#f3ecdc', raised='#e8ddc6', fg='#2b2118',
         accent='#9a3412', description='Low-glare warm cream with high-readability ink for long reading',
         tags=('sepia', 'paper', 'reading', 'warm')),
    dict(id='focus-minimal', name='Focus Minimal', group='Modern', era='Modern · Enterprise',
         mode='dark', page='#0f172a', panel='#1e293b', raised='#334155', fg='#e2e8f0',
         accent='#38bdf8', description='Crisp, low-noise slate and navy for institutional work',
         tags=('enterprise', 'slate', 'navy', 'minimal')),
    # Developer palettes.
    dict(id='nord', name='Nord', group='Modern', era='Modern · Developer palette',
         mode='dark', page='#2e3440', panel='#3b4252', raised='#434c5e', fg='#eceff4',
         accent='#88c0d0', description='Arctic, north-bluish palette',
         tags=('nord', 'arctic', 'blue', 'developer')),
    dict(id='catppuccin-mocha', name='Catppuccin Mocha', group='Modern', era='Modern · Developer palette',
         mode='dark', page='#181825', panel='#1e1e2e', raised='#313244', fg='#cdd6f4',
         accent='#cba6f7', description='Soothing pastel palette, dark flavor',
         tags=('catppuccin', 'pastel', 'mocha', 'developer')),
    dict(id='catppuccin-latte', name='Catppuccin Latte', group='Modern', era='Modern · Developer palette',
         mode='light', page='#eff1f5', panel='#e6e9ef', raised='#ccd0da', fg='#4c4f69',
         accent='#8839ef', description='Soothing pastel palette, light flavor',
         tags=('catppuccin', 'pastel', 'latte', 'developer')),
    dict(id='tokyo-night', name='Tokyo Night', group='Modern', era='Modern · Developer palette',
         mode='dark', page='#16161e', panel='#1a1b26', raised='#292e42', fg='#c0caf5',
         accent='#7aa2f7', description='Deep indigo night palette',
         tags=('tokyo', 'night', 'indigo', 'developer')),
    dict(id='gruvbox-dark', name='Gruvbox Dark', group='Modern', era='Modern · Developer palette',
         mode='dark', page='#1d2021', panel='#282828', raised='#3c3836', fg='#ebdbb2',
         accent='#fe8019', description='Retro-groove warm contrast palette',
         tags=('gruvbox', 'warm', 'brown', 'developer')),
    dict(id='solarized-dark', name='Solarized Dark', group='Modern', era='Modern · Developer palette',
         mode='dark', page='#002b36', panel='#073642', raised='#0e4552', fg='#eee8d5',
         accent='#268bd2', description='Precision colors for machines and people, dark',
         tags=('solarized', 'teal', 'developer')),
    dict(id='solarized-light', name='Solarized Light', group='Modern', era='Modern · Developer palette',
         mode='light', page='#fdf6e3', panel='#eee8d5', raised='#e2dac3', fg='#073642',
         accent='#268bd2', description='Precision colors for machines and people, light',
         tags=('solarized', 'cream', 'developer')),
    dict(id='rose-pine', name='Rose Pine', group='Modern', era='Modern · Developer palette',
         mode='dark', page='#191724', panel='#1f1d2e', raised='#26233a', fg='#e0def4',
         accent='#c4a7e7', description='Soho vibes: muted purple with rose accents',
         tags=('rose', 'pine', 'purple', 'developer')),
    # Accessibility.
    dict(id='high-contrast-dark', name='High Contrast Dark', group='Accessibility',
         era='Accessibility · WCAG AAA', mode='dark', page='#000000', panel='#000000',
         raised='#1f1f1f', fg='#ffffff', accent='#ffd60a', aaa=True, cvd=True,
         description='AAA text contrast, explicit borders and strong focus rings',
         tags=('accessibility', 'contrast', 'aaa', 'low vision')),
    dict(id='high-contrast-light', name='High Contrast Light', group='Accessibility',
         era='Accessibility · WCAG AAA', mode='light', page='#ffffff', panel='#ffffff',
         raised='#ebebeb', fg='#000000', accent='#0037c4', aaa=True, cvd=True,
         description='AAA text contrast, explicit borders and strong focus rings',
         tags=('accessibility', 'contrast', 'aaa', 'low vision')),
    dict(id='colorblind-safe-dark', name='Colorblind-Safe Dark', group='Accessibility',
         era='Accessibility · Color vision', mode='dark', page='#111827', panel='#1f2937',
         raised='#374151', fg='#f3f4f6', accent='#56b4e9', cvd=True,
         description='Blue/orange status colors instead of red/green pairs',
         tags=('accessibility', 'colorblind', 'deuteranopia', 'protanopia')),
    dict(id='colorblind-safe-light', name='Colorblind-Safe Light', group='Accessibility',
         era='Accessibility · Color vision', mode='light', page='#ffffff', panel='#f3f4f6',
         raised='#e5e7eb', fg='#1f2937', accent='#0072b2', cvd=True,
         description='Blue/orange status colors instead of red/green pairs',
         tags=('accessibility', 'colorblind', 'deuteranopia', 'protanopia')),
)

# Accent presets a user may layer over Light, Dark and any modern theme.
# (dark-panel seed, light-panel seed, solid fill seed); every output shade is
# re-solved per theme against that theme's real surfaces.
ACCENT_PRESETS = (
    dict(id='blue', name='Blue', seeds=('#60a5fa', '#2563eb', '#2563eb')),
    dict(id='emerald', name='Emerald', seeds=('#34d399', '#047857', '#047857')),
    dict(id='amber', name='Amber', seeds=('#fbbf24', '#b45309', '#b45309')),
    dict(id='violet', name='Violet', seeds=('#a78bfa', '#7c3aed', '#7c3aed')),
    dict(id='rose', name='Rose', seeds=('#fb7185', '#e11d48', '#e11d48')),
)

# Semantic transcript tones: (dark-panel seed, light-panel seed) and the
# notice tint hue. Mirrors TONE_SEEDS/NOTICE_HUES in build-retro-catalog.py.
TONES = {
    'danger': ('#fca5a5', '#b91c1c', '#ef4444'),
    'warning': ('#fde047', '#a16207', '#eab308'),
    'alert': ('#fdba74', '#c2410c', '#f97316'),
    'info': ('#93c5fd', '#1d4ed8', '#3b82f6'),
    'success': ('#86efac', '#15803d', '#22c55e'),
    'agent': ('#d8b4fe', '#7e22ce', '#a855f7'),
}
# Colorblind-safe tones (Okabe-Ito derived): danger/alert become vermillion
# and orange, success becomes blue, so no meaning rests on red vs green.
CVD_TONES = {
    'danger': ('#ff9a66', '#b03a00', '#d55e00'),
    'warning': ('#f0e442', '#6f6400', '#f0e442'),
    'alert': ('#ffc04d', '#8a5200', '#e69f00'),
    'info': ('#9fd3f5', '#005f8f', '#56b4e9'),
    'success': ('#8fbcff', '#0a4fa3', '#0072b2'),
    'agent': ('#e6a8cc', '#93356c', '#cc79a7'),
}
SYNTAX = {'keyword': '#2563eb', 'string': '#16a34a', 'number': '#ca8a04', 'comment': '#6b7280'}
CVD_SYNTAX = {'keyword': '#cc79a7', 'string': '#0072b2', 'number': '#e69f00', 'comment': '#6b7280'}
NOTICE_TINT, NOTICE_BORDER = .16, .55


def theme_ramp(spec):
    """Gray ramp (step -> rgb) for a modern theme spec."""
    page, panel, raised, fg = (rgb(spec[k]) for k in ('page', 'panel', 'raised', 'fg'))
    aaa = spec.get('aaa', False)
    surfaces = [page, panel, raised]
    mins = ({100: 12, 200: 10, 300: 8.5, 400: 7.6, 500: AAA_TEXT} if aaa else
            {100: 9.1, 200: 7.4, 300: 6.4, 400: 5.2, 500: 4.6})
    ink = high_contrast(panel)
    # Mid-tone palettes (Nord) cannot reach the Atlas Dark targets at all:
    # scale each step between the floor and what pure ink achieves there.
    floor = AAA_TEXT if aaa else AA_TEXT
    achievable = min(contrast(ink, bg) for bg in surfaces) - .05
    if achievable < floor:
        raise ValueError(f'{spec["id"]}: no text color reaches {floor}:1 on its surfaces')
    share = {100: .9, 200: .75, 300: .6, 400: .4, 500: 0}
    mins = {step: max(floor, min(target, floor + (achievable - floor) * share[step]))
            for step, target in mins.items()}
    grays = {900: page, 800: panel, 700: raised}
    grays[100] = fg if all(contrast(fg, bg) >= mins[100] for bg in surfaces) else \
        closest_passing(fg, surfaces, mins[100])
    grays[50] = blend(grays[100], ink, .5)
    # Dimmer text steps keep the Atlas Dark spacing (a fixed share of the way
    # from body text toward the panel), lifted back up where that share would
    # drop below the step's minimum.
    for step, share in ((200, .08), (300, .18), (400, .32), (500, .42)):
        candidate = blend(grays[100], panel, share)
        grays[step] = candidate if all(contrast(candidate, bg) >= mins[step] for bg in surfaces) \
            else dimmest_passing(grays[100], panel, surfaces, mins[step])
    # gray-600 is a border and the hover fill of gray-700 controls; gray-200
    # text on it must still reach AA (AAA for the high-contrast themes).
    grays[600] = hover_surface(raised, fg, .14, [grays[200], grays[100]], AAA_TEXT if aaa else AA_TEXT)
    return grays


def transcript_surfaces(grays):
    return [grays[900], grays[800], grays[700]]


def accent_declarations(grays, mode, seeds, minimum):
    """Accent, focus, link, header and fill variables for one theme/accent."""
    dark_seed, light_seed, fill_seed = (rgb(s) for s in seeds)
    seed = light_seed if mode == 'light' else dark_seed
    fill, fill_fg = fill_pair(fill_seed, minimum)
    if mode == 'light':
        bubble = blend(fill, WHITE, .85)
        bubble_fg = closest_passing(fill, [bubble], minimum)
    else:
        bubble, bubble_fg = fill, fill_fg
    focus = closest_passing(seed, [grays[900], grays[800], grays[700]], NON_TEXT)
    values = {
        'accent': closest_passing(seed, [grays[800]], NON_TEXT),
        'focus-ring': focus,
        'link': closest_passing(seed, [grays[800], grays[900]], minimum),
        'header-menu-accent': closest_passing(seed, [grays[800]], minimum),
        'header-accent': closest_passing(seed, [grays[700]], minimum),
        'header-hover-accent': closest_passing(seed, [grays[600]], minimum),
        'accent-fill-bg': fill, 'accent-fill-fg': fill_fg,
        'user-bubble-bg': bubble, 'user-bubble-fg': bubble_fg,
    }
    return [f'  --atlas-{key}: {hexcolor(value)};' for key, value in values.items()]


def content_declarations(grays, mode, cvd, minimum):
    """Tone, syntax, dim-text and notice aliases (same roles as the retro set)."""
    light = mode == 'light'
    transcript = transcript_surfaces(grays)
    tones = CVD_TONES if cvd else TONES
    syntax = CVD_SYNTAX if cvd else SYNTAX
    lines = [f'  --atlas-syntax-{key}: {hexcolor(closest_passing(rgb(seed), [grays[900]], minimum))};'
             for key, seed in syntax.items()]
    for tone, (dark_seed, light_seed, _hue) in tones.items():
        seed = rgb(light_seed if light else dark_seed)
        lines.append(f'  --atlas-fg-{tone}: {hexcolor(closest_passing(seed, transcript, minimum))};')
    for step in (600, 700):
        lines.append(f'  --atlas-text-gray-{step}: '
                     f'{css_rgb(closest_passing(grays[step], transcript, minimum))};')
    for tone, (dark_seed, light_seed, hue) in tones.items():
        bg = blend(grays[800], rgb(hue), NOTICE_TINT)
        fg = closest_passing(rgb(light_seed if light else dark_seed), [bg], minimum)
        lines += [f'  --atlas-notice-{tone}-bg: {css_rgb(bg)};',
                  f'  --atlas-notice-{tone}-fg: {css_rgb(fg)};',
                  f'  --atlas-notice-{tone}-border: {css_rgb(blend(grays[800], rgb(hue), NOTICE_BORDER))};']
    return lines


def theme_block(spec):
    grays = theme_ramp(spec)
    minimum = AAA_TEXT if spec.get('aaa') else AA_TEXT
    accent = spec['accent']
    lines = [f'[data-atlas-theme="{spec["id"]}"] {{', f'  color-scheme: {spec["mode"]};']
    lines += [f'  --gray-{step}: {css_rgb(grays[step])};' for step in sorted(grays)]
    lines += accent_declarations(grays, spec['mode'], (accent, accent, accent), minimum)
    lines += content_declarations(grays, spec['mode'], spec.get('cvd', False), minimum)
    lines.append('}')
    css = '\n'.join(lines)
    if spec.get('aaa'):
        border = closest_passing(rgb(spec['fg']), transcript_surfaces(grays), NON_TEXT)
        # Explicit borders (WCAG 1.4.11, 3:1) and a heavier focus indicator.
        css += (f'\n[data-atlas-theme="{spec["id"]}"] {{\n'
                f'  --atlas-border: {hexcolor(border)};\n}}\n'
                f':root[data-atlas-theme="{spec["id"]}"] :is(.border-gray-500, .border-gray-600, '
                f'.border-gray-700, .border-gray-800) {{\n'
                f'  border-color: {hexcolor(border)};\n}}\n'
                f':root[data-atlas-theme="{spec["id"]}"] :focus-visible {{\n'
                f'  outline: 3px solid var(--atlas-focus-ring);\n  outline-offset: 2px;\n}}')
    return grays, css


BASE_RAMP = re.compile(r'\[data-theme="(dark|light)"\]\s*\{([^{}]*)\}')


def base_ramps(index_css):
    """Gray ramps of the Atlas Dark/Light themes, as index.css declares them."""
    ramps = {}
    for mode, body in BASE_RAMP.findall(index_css):
        ramps[mode] = {int(k): tuple(map(int, v.split()))
                       for k, v in re.findall(r'--gray-(\d+):\s*([\d ]+);', body)}
    if set(ramps) != {'dark', 'light'} or any(len(r) != 10 for r in ramps.values()):
        raise ValueError('Could not read the Dark/Light gray ramps from index.css')
    return ramps


def validate_catalog():
    ids = [spec['id'] for spec in MODERN_THEMES]
    if len(ids) != len(set(ids)) or not all(re.fullmatch(r'[a-z0-9][a-z0-9-]*', i) for i in ids):
        raise ValueError('Modern theme IDs must be unique lowercase slugs')
    if {'dark', 'light'} & set(ids):
        raise ValueError('Modern theme IDs may not shadow the base themes')
    for spec in MODERN_THEMES:
        if spec['mode'] not in ('dark', 'light') or spec['group'] not in ('Modern', 'Accessibility'):
            raise ValueError(f'Bad mode or group for {spec["id"]}')
        for key in ('page', 'panel', 'raised', 'fg', 'accent'):
            rgb(spec[key])
    return ids


def build_modern(index_css, retro_ids):
    """{filename: content} for the modern theme assets."""
    ids = validate_catalog()
    if set(ids) & set(retro_ids):
        raise ValueError('Modern theme IDs collide with retro IDs')
    header = ('/* Generated by frontend/scripts/build-retro-catalog.py (modern_themes.py); do not edit.\n'
              ' * Modern, non-retro themes and accent presets (issue #1308). Always bundled,\n'
              ' * independent of VITE_FEATURE_RETRO_THEMES / FEATURE_RETRO_THEMES_ENABLED.\n'
              ' * Every text color is solved to 4.5:1 (7:1 for high-contrast themes)\n'
              ' * against the surfaces it sits on. Hex seeds only; no remote assets.\n'
              ' */')
    blocks, ramps = [header], {}
    for spec in MODERN_THEMES:
        grays, css = theme_block(spec)
        ramps[spec['id']] = (grays, spec['mode'], AAA_TEXT if spec.get('aaa') else AA_TEXT)
        blocks.append(css)
    for mode, grays in base_ramps(index_css).items():
        ramps[mode] = (grays, mode, AA_TEXT)
    blocks.append('/* Accent presets: [data-atlas-accent] is only set by ThemeContext and the\n'
                  ' * first-paint bootstrap for the themes listed in ACCENT_THEME_IDS. */')
    accent_ids = ['dark', 'light', *ids]
    for theme_id in accent_ids:
        grays, mode, minimum = ramps[theme_id]
        for preset in ACCENT_PRESETS:
            lines = accent_declarations(grays, mode, preset['seeds'], minimum)
            blocks.append(f'[data-atlas-theme="{theme_id}"][data-atlas-accent="{preset["id"]}"] {{\n'
                          + '\n'.join(lines) + '\n}')
    catalog = [{
        'id': spec['id'], 'name': spec['name'], 'era': spec['era'], 'group': spec['group'],
        'description': spec['description'], 'mode': spec['mode'], 'tags': list(spec['tags']),
        'contrast': 'AAA' if spec.get('aaa') else 'AA',
        'preview': {'background': spec['page'], 'surface': spec['raised'],
                    'foreground': spec['fg'], 'accent': spec['accent']},
    } for spec in MODERN_THEMES]
    presets = [{'id': p['id'], 'name': p['name'], 'swatch': p['seeds'][2]} for p in ACCENT_PRESETS]
    js = ('// Generated by frontend/scripts/build-retro-catalog.py (modern_themes.py); do not edit.\n'
          '// Modern, non-retro themes and accent presets (issue #1308). Always bundled.\n'
          'export const MODERN_THEMES = Object.freeze(\n  '
          + json.dumps(catalog, indent=2).replace('\n', '\n  ')
          + '.map(entry => Object.freeze({\n'
          '    ...entry, preview: Object.freeze(entry.preview), tags: Object.freeze(entry.tags),\n'
          '  }))\n)\n\n'
          'export const ACCENT_PRESETS = Object.freeze(\n  '
          + json.dumps(presets, indent=2).replace('\n', '\n  ')
          + '.map(entry => Object.freeze(entry))\n)\n\n'
          '// Themes that accept a user accent override (retro themes keep their own).\n'
          'export const ACCENT_THEME_IDS = Object.freeze('
          + json.dumps(accent_ids) + ')\n')
    css = '\n\n'.join(blocks) + '\n'
    return {'css': css, 'js': js, 'modes': {spec['id']: spec['mode'] for spec in MODERN_THEMES},
            'accent_ids': accent_ids, 'accent_presets': [p['id'] for p in ACCENT_PRESETS]}
