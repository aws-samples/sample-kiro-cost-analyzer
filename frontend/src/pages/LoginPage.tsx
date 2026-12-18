import { useState } from 'react';
import { useSearchParams } from 'react-router';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useAuth } from '../auth/useAuth';
import { useI18n } from '../i18n/useI18n';
import logo from '../assets/logo.png';

/**
 * Stable slug the auth backend appends to the sign-in redirect when the
 * caller authenticated against the IdP but is not entitled to this
 * application. Every other slug is a transient failure the user may retry.
 */
const NOT_AUTHORIZED_ERROR = 'not_authorized';

export default function LoginPage() {
  const { login } = useAuth();
  const { t } = useI18n();
  const [searchParams] = useSearchParams();

  const [loading, setLoading] = useState(false);
  const [requestError, setRequestError] = useState<string | null>(null);

  // A failed callback bounces back here with `?error=<slug>`. The slug is a
  // machine code; the prose comes from the catalog.
  const callbackError = searchParams.get('error');
  const errorMessage =
    requestError ??
    (callbackError === NOT_AUTHORIZED_ERROR
      ? t('login.error.notAuthorized')
      : callbackError
        ? t('login.error.retry')
        : null);

  const handleSignIn = async () => {
    setRequestError(null);
    setLoading(true);
    try {
      await login();
      // On success the browser navigates away to the IdP; keep the button
      // busy until it does.
    } catch {
      setRequestError(t('login.error.retry'));
      setLoading(false);
    }
  };

  return (
    <Box padding={{ top: 'xxxl' }} textAlign="center">
      <SpaceBetween size="l" alignItems="center">
        <img
          src={logo}
          alt={t('brand.logoAlt')}
          style={{ maxHeight: 180, maxWidth: '100%', objectFit: 'contain' }}
          onError={(e) => {
            (e.target as HTMLImageElement).style.display = 'none';
          }}
        />
        <Box variant="h1">{t('brand.productName')}</Box>
        <Box variant="p" color="text-body-secondary">
          {t('login.tagline')}
        </Box>
        <Container header={<Header variant="h2">{t('login.title')}</Header>}>
          <SpaceBetween size="l">
            {errorMessage && <Alert type="error">{errorMessage}</Alert>}
            <Button variant="primary" loading={loading} onClick={handleSignIn}>
              {t('login.submit')}
            </Button>
          </SpaceBetween>
        </Container>
      </SpaceBetween>
    </Box>
  );
}
