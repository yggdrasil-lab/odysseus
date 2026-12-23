import React from 'react'
import {
  IosInstallBanner as SharedIosInstallBanner,
  shouldShowIosInstallBanner,
} from '@yggdrasil-lab/ui'

export { shouldShowIosInstallBanner }

const DISMISS_STORAGE_KEY = 'odysseus:ios-install-banner-dismissed'
const BANNER_DESCRIPTION =
  'Tap Share then Add to Home Screen so iOS keeps your saved offline trips, PDFs, and MapPacks beyond 7 days.'

export const IosInstallBanner: React.FC = () => (
  <SharedIosInstallBanner
    appName="Odysseus"
    storageKey={DISMISS_STORAGE_KEY}
    description={BANNER_DESCRIPTION}
  />
)
