/**
 * Keep NSIS inline directives out of batch-wrapper argv. NSIS parses -X text as
 * script before stdin; prepending it gives the same order without cmd.exe
 * reinterpreting the quotes in OutFile / VIAddVersionKey. Defines and all other
 * compiler switches retain their original bytes and command-line semantics.
 * @param {string[]} args
 * @param {string} script
 * @returns {{ args: string[], script: string }}
 */
export function nsisCompilerInput(args, script) {
  const directives = []
  const switches = []
  for (const argument of args) {
    if (argument.startsWith('-X')) {
      // cross-spawn refuses these in batch argv; moving to stdin must not make
      // a formerly rejected metadata newline into a second compiler command.
      if (/[\r\n]/.test(argument)) throw new TypeError('NSIS inline directives cannot contain line breaks')
      directives.push(argument.slice(2))
    } else switches.push(argument)
  }
  if (!directives.length) return { args: switches, script }
  const bom = script.startsWith('\uFEFF') ? '\uFEFF' : ''
  return { args: switches, script: `${bom}${directives.join('\n')}\n${script.slice(bom.length)}` }
}
