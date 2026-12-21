import { getErrorMessage } from "../../api/client";

/**
 * Runs an action dialog submit: closes the dialog only when `run` succeeds; on failure the dialog
 * stays open with the user's input and shows the error.
 */
export async function submitActionDialog(
  run: () => Promise<void>,
  handlers: { close: () => void; showError: (message: string) => void },
): Promise<void> {
  try {
    await run();
  } catch (err) {
    handlers.showError(getErrorMessage(err));
    return;
  }
  handlers.close();
}
