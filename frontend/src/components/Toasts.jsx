import { AnimatePresence, motion } from "motion/react";
import { CircleAlert, CircleCheck } from "lucide-react";
import { useToast } from "../store";
import { spring } from "./ui";

export default function Toasts() {
  const toast = useToast();
  return (
    <div className="toasts" aria-live="polite">
      <AnimatePresence initial={false}>
        {toast.items.map((x) => (
          <motion.div
            key={x.id}
            layout
            className={`toast ${x.kind}`}
            initial={{ opacity: 0, y: 24, scale: 0.96 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 12, scale: 0.96 }}
            transition={spring}
            onClick={() => toast.dismiss(x.id)}
          >
            {x.kind === "error" ? <CircleAlert size={17} /> : <CircleCheck size={17} />}
            <div className="min0">
              <div className="toast-title">{x.title}</div>
              {x.body && <div className="toast-body">{x.body}</div>}
            </div>
          </motion.div>
        ))}
      </AnimatePresence>
    </div>
  );
}
