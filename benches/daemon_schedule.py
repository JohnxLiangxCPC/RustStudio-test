from pathlib import Path

def worker(pid):
    tasks = [path for path in Path(f"/proc/{pid}/task").iterdir() if path.name != str(pid)]
    if len(tasks) != 1:
        raise ValueError("expected one private daemon worker")
    task, = tasks
    # The command name may contain parentheses and spaces. Field 22
    # distinguishes a reused thread ID from the original worker.
    born = int((task / "stat").read_text().rsplit(")", 1)[-1].split()[19])
    return task, born
