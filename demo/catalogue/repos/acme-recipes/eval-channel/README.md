# eval-channel

Runs the acme channel's `eval/toy-accuracy@1` as one target. The recipe's
`steps:` requirement names the reference and the range its resolution must
satisfy; `gb recipe lock` resolves it through the space's channel
subscriptions and writes `eval-channel.lock.yaml` next to the recipe, so a
build of the recipe runs the exact release the lock pins.
