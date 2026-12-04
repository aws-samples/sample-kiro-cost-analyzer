import { colorBorderDividerDefault, colorTextBodySecondary, colorTextBodyDefault } from '@cloudscape-design/design-tokens';
import { integerTicks, textOn } from '../utils/planColors';

export interface StackSegment {
  key: string;
  label: string;
  value: number;
  color: string;
}

export interface StackBar {
  key: string;
  label: string;
  segments: StackSegment[];
}

interface Props {
  bars: StackBar[];
  orientation: 'horizontal' | 'vertical';
  ariaLabel: string;
  /** Text for a segment's accessible name, e.g. "Kiro Pro, Up to 25%: 88 people". */
  segmentName: (bar: StackBar, seg: StackSegment) => string;
  formatNumber: (n: number) => string;
  onSegmentClick: (bar: StackBar, seg: StackSegment) => void;
  /** Width of the row labels in horizontal mode, in px. */
  labelWidth?: number;
  height?: number;
}

const total = (b: StackBar) => b.segments.reduce((s, x) => s + x.value, 0);

/**
 * Stacked bars with the count printed inside each segment and the total at the end
 * (right of a horizontal bar, above a vertical column). Only segments with people in
 * them are drawn, and each one is a real button, so an empty cell is never clickable.
 * The axis uses whole numbers.
 */
export default function StackedBarChart({
  bars, orientation, ariaLabel, segmentName, formatNumber, onSegmentClick, labelWidth = 230, height = 260,
}: Props) {
  const max = Math.max(1, ...bars.map(total));
  const ticks = integerTicks(max);
  const axisMax = ticks[ticks.length - 1];
  const common = { color: colorTextBodyDefault, fontSize: 13 } as const;

  const segmentButton = (bar: StackBar, seg: StackSegment, style: React.CSSProperties) => (
    <button
      key={seg.key}
      type="button"
      title={segmentName(bar, seg)}
      aria-label={segmentName(bar, seg)}
      onClick={() => onSegmentClick(bar, seg)}
      style={{
        background: seg.color, color: textOn(seg.color), border: 0, padding: 0, cursor: 'pointer',
        fontWeight: 600, fontSize: 12, display: 'flex', alignItems: 'center', justifyContent: 'center',
        overflow: 'hidden', ...style,
      }}
    >
      {formatNumber(seg.value)}
    </button>
  );

  if (orientation === 'horizontal') {
    return (
      <div role="group" aria-label={ariaLabel} style={common}>
        {bars.map((bar) => (
          <div key={bar.key} style={{ display: 'flex', alignItems: 'center', margin: '6px 0' }}>
            <div style={{ width: labelWidth, flex: 'none', paddingRight: 12, textAlign: 'right' }}>{bar.label}</div>
            <div style={{ flex: 1, display: 'flex', alignItems: 'center' }}>
              <div style={{ display: 'flex', width: `${(total(bar) / axisMax) * 100}%`, height: 30, borderRadius: 4, overflow: 'hidden' }}>
                {bar.segments.filter((s) => s.value > 0).map((s) =>
                  segmentButton(bar, s, { width: `${(s.value / total(bar)) * 100}%`, height: '100%', minWidth: 22 }))}
              </div>
              <strong style={{ marginLeft: 8 }}>{formatNumber(total(bar))}</strong>
            </div>
          </div>
        ))}
        <div style={{ display: 'flex', marginLeft: labelWidth, color: colorTextBodySecondary, fontSize: 12 }} aria-hidden="true">
          <div style={{ position: 'relative', flex: 1, height: 18, borderTop: `1px solid ${colorBorderDividerDefault}` }}>
            {ticks.map((t) => (
              <span key={t} style={{ position: 'absolute', left: `${(t / axisMax) * 100}%`, transform: 'translateX(-50%)' }}>{t}</span>
            ))}
          </div>
        </div>
      </div>
    );
  }

  const plot = height;
  return (
    <div role="group" aria-label={ariaLabel} style={{ ...common, display: 'flex' }}>
      <div style={{ position: 'relative', width: 36, height: plot + 28, flex: 'none', color: colorTextBodySecondary, fontSize: 12 }} aria-hidden="true">
        {ticks.map((t) => (
          <span key={t} style={{ position: 'absolute', right: 6, bottom: 28 + (t / axisMax) * plot - 8 }}>{t}</span>
        ))}
      </div>
      <div style={{ position: 'relative', flex: 1 }}>
        {ticks.map((t) => (
          <div key={t} aria-hidden="true" style={{
            position: 'absolute', left: 0, right: 0, bottom: 28 + (t / axisMax) * plot,
            borderTop: `1px ${t === 0 ? 'solid' : 'dashed'} ${colorBorderDividerDefault}`,
          }} />
        ))}
        <div style={{ display: 'flex', justifyContent: 'space-around', alignItems: 'flex-end', height: plot + 28, position: 'relative' }}>
          {bars.map((bar) => (
            <div key={bar.key} style={{ width: 90, display: 'flex', flexDirection: 'column', alignItems: 'center' }}>
              <strong>{total(bar) > 0 ? formatNumber(total(bar)) : ''}</strong>
              <div style={{ display: 'flex', flexDirection: 'column-reverse', width: 56, height: (total(bar) / axisMax) * plot, borderRadius: '4px 4px 0 0', overflow: 'hidden' }}>
                {bar.segments.filter((s) => s.value > 0).map((s) =>
                  segmentButton(bar, s, { width: '100%', height: `${(s.value / total(bar)) * 100}%`, minHeight: 16 }))}
              </div>
              <div style={{ height: 28, display: 'flex', alignItems: 'center', textAlign: 'center' }}>{bar.label}</div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
