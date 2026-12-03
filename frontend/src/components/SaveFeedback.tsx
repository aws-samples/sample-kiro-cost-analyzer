import StatusIndicator from '@cloudscape-design/components/status-indicator';

export interface SaveResult {
  type: 'success' | 'error';
  text: string;
}

/**
 * Result of a Save, rendered right next to the Save button so it is visible
 * where the user is (not only at the top of a long form). The wrapper is a
 * polite live region so screen readers announce the result.
 */
export default function SaveFeedback({ result }: { result: SaveResult | null }) {
  return (
    <div role="status" aria-live="polite" data-testid="save-feedback">
      {result && <StatusIndicator type={result.type}>{result.text}</StatusIndicator>}
    </div>
  );
}
