//Copyright 2022~2024 DevGrain. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Kismet/BlueprintFunctionLibrary.h"
#include "Editor/Script/JointScriptingTypes.h"
#include "JointDslLibrary.generated.h"

class UJointManager;

/**
 * A new-file template: a .jdsl file in a _dsl/_new folder (of a plugin's vocabulary or of the project) with ${asset} where the asset goes.
 */
USTRUCT(BlueprintType)
struct JOINTDSL_API FJointDslTemplate
{
	GENERATED_BODY()

public:

	/** The file name without .jdsl, ex) dialogue. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Joint DSL")
	FString Name;

	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Joint DSL")
	FString File;

	/** The first comment line of the template. */
	UPROPERTY(VisibleAnywhere, BlueprintReadOnly, Category = "Joint DSL")
	FString Description;
};

/**
 * Helpers of the Joint DSL. A Joint manager links to its .jdsl file with the JointDSL file format (UJointDslFormat),
 * and the Joint scripting operations (UJointScriptingLibrary, the JointScript commandlet, joint_scripting) do the rest.
 */
UCLASS()
class JOINTDSL_API UJointDslLibrary : public UBlueprintFunctionLibrary
{
	GENERATED_BODY()

public:

	/**
	 * Compile a .jdsl file to the text of a joint-text document, without applying it. For debugging: Joint reads .jdsl files by itself.
	 * Uses <Project>/JointScripts/_schema/joint-catalog.json, and writes it first when it is missing.
	 * @param OutText The document. Empty when the file has errors.
	 * @return Messages hold the errors and warnings with their file, line and column. Dependencies: the imported files.
	 */
	UFUNCTION(BlueprintCallable, Category = "Joint DSL")
	static FJointScriptResult CompileFile(const FString& FilePath, FString& OutText);

	/** The new-file templates of the project: the plugins' vocabularies, then the project's JointScripts/_dsl/_new (which wins on the same name). */
	UFUNCTION(BlueprintCallable, Category = "Joint DSL")
	static TArray<FJointDslTemplate> GetNewFileTemplates();

	/**
	 * The .jdsl file for a new asset: <Plugin>/JointScripts/<path> for an asset of a plugin inside the project
	 * (ex, /JointDSL/Examples/JM_A -> Plugins/JointDSL/JointScripts/Examples/JM_A.jdsl), else <Project>/JointScripts/<package path>.jdsl.
	 */
	UFUNCTION(BlueprintPure, Category = "Joint DSL")
	static FString GetDefaultFile(const FString& Asset);

	/**
	 * Start a new Joint manager from a template: write the .jdsl file, apply it (creating the Joint manager), link the Joint manager to it and save it.
	 * Nothing is left behind when a step fails: the written file is deleted again.
	 * @param Asset The package path of the new Joint manager, ex) /Game/Story/JM_Greeting. It must not exist.
	 * @param Template The name of a template (GetNewFileTemplates).
	 * @param File Empty: GetDefaultFile(Asset). It must not exist.
	 */
	UFUNCTION(BlueprintCallable, Category = "Joint DSL")
	static FJointScriptResult CreateFile(const FString& Asset, const FString& Template, const FString& File);

public:

	static bool IsDslFile(const FString& FilePath);

	/** Definitions that documents import (a file in a _dsl folder), not a document. */
	static bool IsVocabularyFile(const FString& FilePath);

	static FString NormalizePath(const FString& FilePath);
};
