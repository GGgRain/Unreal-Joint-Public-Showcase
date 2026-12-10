//Copyright 2022~2024 DevGrain. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Editor/Script/JointFileFormat.h"
#include "JointDslFormat.generated.h"

/**
 * The Joint DSL (.jdsl) as a Joint file format. A Joint manager links to its .jdsl file, and Joint keeps them in sync:
 * the editor applies the file when it or a file it imports changes, and the JointScript commandlet and joint_scripting work on .jdsl files.
 *
 * - Read: compiles the file with Tools/joint_dsl.py. Messages keep their file, line and column. Dependencies: the imported files (vocabularies).
 *   SourceMap: the line that defines each node.
 * - Write: only a new file (CreateOnly). A .jdsl file is written by people, and writing it from the Joint manager would lose its templates and objects,
 *   so a link to a .jdsl file is read only. A new file is the generic DSL of the Joint manager (joint_dsl.py decompile), to move it to the DSL.
 * - A vocabulary (a file in a _dsl folder) is not a document: Read refuses it, and searches of folders skip it.
 */
UCLASS()
class JOINTDSL_API UJointDslFormat : public UJointFileFormat
{
	GENERATED_BODY()

public:

	UJointDslFormat();

	virtual FJointFormatResult Read_Implementation(const FString& FilePath) override;
	virtual FJointFormatResult Write_Implementation(const FString& Document, const FString& FilePath, bool bNewFile) override;
	virtual bool IsDocument_Implementation(const FString& FilePath) const override;
};
