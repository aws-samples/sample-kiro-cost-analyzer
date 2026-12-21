/** Status stored by the ETL in SSM and returned by GET /api/config. */
export function etlStatusDisplay(status: string | null | undefined) {
  switch (status?.toLowerCase()) {
    case 'success':
      return { type: 'success', label: 'dashboard.etl.success' } as const;
    case 'error':
    case 'failed':
      return { type: 'error', label: 'dashboard.etl.error' } as const;
    case 'running':
    case 'in_progress':
      return { type: 'info', label: 'dashboard.etl.running' } as const;
    default:
      return { type: 'stopped', label: 'dashboard.etl.noExecution' } as const;
  }
}
