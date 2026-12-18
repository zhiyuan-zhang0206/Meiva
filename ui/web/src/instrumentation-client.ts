import { installNextAssetRecovery } from "./next-asset-recovery";

installNextAssetRecovery(window, Date.now, () => window.location.reload());
