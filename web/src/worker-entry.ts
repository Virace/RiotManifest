import { serve } from "./worker.js";

serve(globalThis as unknown as MessagePort);
